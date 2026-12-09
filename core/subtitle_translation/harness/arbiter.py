"""Deterministic local verification gates and lossless import back into MFA/export."""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from ..artifacts import atomic_write_json, atomic_write_text, file_sha256, json_sha256, read_json_object, text_sha256
from ..bilingual_translation import log_events, log_translation, source_ranges, split_row_events, translation_row_text, whole_event
from ..chapters import Chapter, translated_chapters
from ..project_logging import log
from ..source_review import (
    REVIEW_POLICY,
    REVIEW_SCHEMA,
    SourceUnit,
    compose_adopted_text,
    fallback_review,
    publish_review,
    review_input_identity,
    validate_review,
)
from .adapter import HARNESS_SPLIT_VERSION, HARNESS_WHOLE_VERSION
from .bundle import JOB_MANIFEST_NAME, verify_input_integrity


MAX_REPORTED_ERRORS = 30
_PLACEHOLDER_PATTERNS = (
    re.compile(r"^\s*(?:\.{3,}|…+|todo|tbd|n/a|待翻译|待译|略)\s*$", re.IGNORECASE),
    re.compile(r"^\s*\[(?:todo|tbd|placeholder|translate|待翻译)\]\s*$", re.IGNORECASE),
)


@dataclass(frozen=True)
class ImportedHarnessBundle:
    transcript: Any
    text_checkpoint: Path
    review: dict[str, Any] | None
    translated_metadata: dict[str, Any] | None


def _units_from_manifest(manifest: dict[str, Any]) -> list[SourceUnit]:
    return [
        SourceUnit(
            id=int(item["id"]),
            text=str(item["text"]),
            start=float(item["start"]),
            end=float(item["end"]),
            source_id=str(item["source_id"]),
        )
        for item in manifest["source_units"]
    ]


def _chapters_from_manifest(manifest: dict[str, Any]) -> list[Chapter]:
    return [
        Chapter(id=int(item["id"]), start_time=float(item["start_time"]), title=str(item["title"]))
        for item in manifest.get("chapters", [])
    ]


def _parse_source_review_submission(
    raw: dict[str, Any],
    units: list[SourceUnit],
    source_lang_code: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    by_id = {unit.id: unit for unit in units}

    if "edits" in raw and "items" in raw:
        return [], [{"code": "invalid_schema", "message": "source_review.json must contain either 'edits' or 'items', not both"}]

    if "edits" in raw:
        raw_edits = raw.get("edits")
        if not isinstance(raw_edits, list):
            return [], [{"code": "invalid_schema", "message": "'edits' must be a JSON array"}]
        edits_by_id: dict[int, dict[str, Any]] = {}
        for entry in raw_edits:
            if not isinstance(entry, dict):
                errors.append({"code": "invalid_item", "message": "each edit entry must be a JSON object"})
                continue
            item_id = entry.get("id")
            if type(item_id) is not int or item_id not in by_id:
                errors.append({"id": item_id, "code": "unknown_id", "message": f"unknown or non-integer ASR unit id: {item_id!r}"})
                continue
            if item_id in edits_by_id:
                errors.append({"id": item_id, "code": "duplicate_id", "message": f"duplicate edit for unit id {item_id}"})
                continue
            row = {
                "id": item_id,
                source_lang_code: entry.get(source_lang_code),
                "decision": "edit",
                "basis": entry.get("basis"),
                "reason": entry.get("reason", ""),
            }
            edits_by_id[item_id] = row
        if errors:
            return [], errors
        validated: list[dict[str, Any]] = []
        for unit in units:
            if unit.id in edits_by_id:
                try:
                    validated.append(
                        validate_review(edits_by_id[unit.id], unit, source_lang_code, language=source_lang_code)
                    )
                except ValueError as error:
                    errors.append({"id": unit.id, "code": "review_validation_failed", "message": str(error)})
            else:
                validated.append(
                    validate_review(
                        {
                            "id": unit.id,
                            source_lang_code: unit.text,
                            "decision": "keep",
                            "basis": "candidate",
                            "reason": "",
                        },
                        unit,
                        source_lang_code,
                        language=source_lang_code,
                    )
                )
        return validated, errors

    if "items" in raw:
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            return [], [{"code": "invalid_schema", "message": "'items' must be a JSON array"}]
        rows_by_id: dict[int, dict[str, Any]] = {}
        for entry in raw_items:
            if not isinstance(entry, dict):
                errors.append({"code": "invalid_item", "message": "each review item must be a JSON object"})
                continue
            item_id = entry.get("id")
            if type(item_id) is not int or item_id not in by_id:
                errors.append({"id": item_id, "code": "unknown_id", "message": f"unknown or non-integer ASR unit id: {item_id!r}"})
                continue
            if item_id in rows_by_id:
                errors.append({"id": item_id, "code": "duplicate_id", "message": f"duplicate item for unit id {item_id}"})
                continue
            rows_by_id[item_id] = entry
        missing = [unit.id for unit in units if unit.id not in rows_by_id]
        if missing:
            errors.append({"code": "missing_ids", "message": f"missing unit ids: {missing[:20]}"})
        if errors:
            return [], errors
        validated = []
        for unit in units:
            try:
                validated.append(
                    validate_review(rows_by_id[unit.id], unit, source_lang_code, language=source_lang_code)
                )
            except ValueError as error:
                errors.append({"id": unit.id, "code": "review_validation_failed", "message": str(error)})
        return validated, errors

    return [], [{"code": "invalid_schema", "message": "source_review.json must contain an 'edits' or 'items' array"}]


def _build_frozen_transcript(manifest: dict[str, Any], review_payload: dict[str, Any]):
    import translate_srt as t
    from .. import windowed_mfa

    source = t.load_transcript(manifest["source_json_path"])
    if manifest["mfa_enabled"]:
        return windowed_mfa.text_source(review_payload, source)
    cloned = copy.deepcopy(source)
    cloned.raw.pop("word_segments", None)
    for seg in cloned.segments:
        seg.proofread_text = ""
        seg.translation = ""
        seg.split_events = []
        seg.split_status = seg.split_reason = seg.split_reason_detail = ""
        seg.event_plan_key = seg.translation_key = seg.proofread_key = ""
    return cloned


def _write_sentence_parts(
    job_dir: Path,
    manifest: dict[str, Any],
    transcript: Any,
    review_payload: dict[str, Any],
    *,
    glossary_sha256: str,
    source_review_sha256: str,
) -> dict[str, Any]:
    work_dir = job_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    for stale in work_dir.glob("sentences_part_*.json"):
        stale.unlink(missing_ok=True)

    part_size = int(manifest.get("sentence_part_size") or 100)
    segments = transcript.segments
    chunks = [segments[i : i + part_size] for i in range(0, len(segments), part_size)] or [[]]
    total_parts = len(chunks)
    parts_meta: list[dict[str, Any]] = []
    for part_index, chunk in enumerate(chunks, start=1):
        input_rel = f"work/sentences_part_{part_index:03d}.json"
        output_rel = f"out/subtitles_part_{part_index:03d}.json"
        part_payload = {
            "part": part_index,
            "total_parts": total_parts,
            "source_lang": manifest["source_lang_code"],
            "target_lang": manifest["target_lang_code"],
            "split_enabled": bool(manifest["split_enabled"]),
            "sentences": [{"id": seg.index, "source": seg.text} for seg in chunk],
        }
        part_path = job_dir / input_rel
        atomic_write_json(part_path, part_payload)
        parts_meta.append(
            {
                "part": part_index,
                "input_file": input_rel,
                "output_file": output_rel,
                "sentence_ids": [seg.index for seg in chunk],
                "input_sha256": file_sha256(part_path),
            }
        )

    review_state = {
        "schema_version": 1,
        "job_identity": manifest["job_identity"],
        "skip_knowledge": bool(manifest["skip_knowledge"]),
        "glossary_sha256": glossary_sha256,
        "source_review_sha256": source_review_sha256,
        "review": review_payload,
        "sentence_count": len(segments),
        "parts": parts_meta,
    }
    atomic_write_json(work_dir / "review_state.json", review_state)
    return review_state


def prepare_skipped_knowledge_sentences(job_dir: Path) -> dict[str, Any]:
    """Pre-generate work/sentences_part_*.json when PIPELINE_SKIP_KNOWLEDGE=1."""
    manifest = verify_input_integrity(job_dir)
    units = _units_from_manifest(manifest)
    items = [fallback_review(unit, "knowledge_skipped") for unit in units]
    source_lang = manifest["source_lang_code"]
    text, source_map = compose_adopted_text(items, source_lang)
    review_payload = {
        "schema_version": REVIEW_SCHEMA,
        "policy": REVIEW_POLICY,
        "language": source_lang,
        "generation": "knowledge-skipped",
        "items": items,
        "text": text,
        "text_sha256": text_sha256(text),
        "source_map": source_map,
    }
    transcript = _build_frozen_transcript(manifest, review_payload)
    return _write_sentence_parts(
        job_dir,
        manifest,
        transcript,
        review_payload,
        glossary_sha256="",
        source_review_sha256="",
    )


def run_commit_review(job_dir: Path) -> dict[str, Any]:
    """Deterministic Gate 1: validate glossary + source_review, then run pySBD sentence planning."""
    import translate_srt as t

    try:
        manifest = verify_input_integrity(job_dir)
    except (OSError, ValueError) as error:
        return {
            "ok": False,
            "stage": "commit-review",
            "error_count": 1,
            "errors": [{"code": "input_integrity_error", "message": str(error)}],
        }

    if manifest["skip_knowledge"]:
        state = prepare_skipped_knowledge_sentences(job_dir)
        return {
            "ok": True,
            "stage": "commit-review",
            "sentence_count": state["sentence_count"],
            "parts": [p["input_file"] for p in state["parts"]],
            "expected_output_parts": [p["output_file"] for p in state["parts"]],
        }

    errors: list[dict[str, Any]] = []
    glossary_path = job_dir / "out" / "glossary.md"
    review_path = job_dir / "out" / "source_review.json"
    glossary_text = ""
    if not glossary_path.is_file():
        errors.append({"code": "missing_glossary", "message": "out/glossary.md is missing"})
    else:
        glossary_text = glossary_path.read_text(encoding="utf-8", errors="replace").strip()
        if not glossary_text:
            errors.append({"code": "empty_glossary", "message": "out/glossary.md must be non-empty"})
        elif glossary_text.startswith(t.GLOSSARY_FALLBACK_MARKER):
            errors.append({"code": "fallback_glossary", "message": "out/glossary.md cannot be a metadata-only fallback"})

    units = _units_from_manifest(manifest)
    source_lang = manifest["source_lang_code"]
    validated_items: list[dict[str, Any]] = []
    if not review_path.is_file():
        errors.append({"code": "missing_source_review", "message": "out/source_review.json is missing"})
    else:
        try:
            raw_review = read_json_object(review_path)
        except (OSError, ValueError) as error:
            errors.append({"code": "invalid_json", "message": f"out/source_review.json is invalid JSON: {error}"})
        else:
            validated_items, review_errors = _parse_source_review_submission(raw_review, units, source_lang)
            errors.extend(review_errors)

    if errors:
        return {
            "ok": False,
            "stage": "commit-review",
            "error_count": len(errors),
            "errors": errors[:MAX_REPORTED_ERRORS],
        }

    try:
        text, source_map = compose_adopted_text(validated_items, source_lang)
        review_payload = {
            "schema_version": REVIEW_SCHEMA,
            "policy": REVIEW_POLICY,
            "language": source_lang,
            "items": validated_items,
            "text": text,
            "text_sha256": text_sha256(text),
            "source_map": source_map,
        }
        transcript = _build_frozen_transcript(manifest, review_payload)
        state = _write_sentence_parts(
            job_dir,
            manifest,
            transcript,
            review_payload,
            glossary_sha256=file_sha256(glossary_path),
            source_review_sha256=file_sha256(review_path),
        )
    except (OSError, ValueError) as error:
        return {
            "ok": False,
            "stage": "commit-review",
            "error_count": 1,
            "errors": [{"code": "sentence_planning_failed", "message": str(error)}],
        }

    return {
        "ok": True,
        "stage": "commit-review",
        "sentence_count": state["sentence_count"],
        "parts": [p["input_file"] for p in state["parts"]],
        "expected_output_parts": [p["output_file"] for p in state["parts"]],
    }


def _looks_like_placeholder(text: str) -> bool:
    return any(pattern.match(text) for pattern in _PLACEHOLDER_PATTERNS)


def _validate_metadata_output(job_dir: Path, manifest: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if not manifest.get("has_metadata"):
        return None, []
    meta_path = job_dir / "out" / "metadata.json"
    if not meta_path.is_file():
        return None, [{"code": "missing_metadata", "message": "out/metadata.json is required for this video"}]
    try:
        data = read_json_object(meta_path)
    except (OSError, ValueError) as error:
        return None, [{"code": "invalid_metadata_json", "message": f"out/metadata.json is invalid JSON: {error}"}]

    errors: list[dict[str, Any]] = []
    title = data.get("title", "")
    description = data.get("description", "")
    tags = data.get("tags", [])
    chapters_out = data.get("chapters", [])
    if not isinstance(title, str):
        errors.append({"code": "invalid_metadata", "message": "metadata.title must be a string"})
    if not isinstance(description, str):
        errors.append({"code": "invalid_metadata", "message": "metadata.description must be a string"})
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        errors.append({"code": "invalid_metadata", "message": "metadata.tags must be a list of strings"})

    expected_chapters = _chapters_from_manifest(manifest)
    if expected_chapters:
        if not isinstance(chapters_out, list):
            errors.append({"code": "invalid_metadata", "message": "metadata.chapters must be a list"})
        else:
            seen_ids: set[int] = set()
            expected_ids = {chapter.id for chapter in expected_chapters}
            for item in chapters_out:
                if not isinstance(item, dict):
                    errors.append({"code": "invalid_chapter", "message": "each chapter must be an object with id and title"})
                    continue
                cid = item.get("id")
                ctitle = item.get("title")
                if type(cid) is not int or cid not in expected_ids:
                    errors.append({"code": "invalid_chapter_id", "message": f"unexpected chapter id: {cid!r}"})
                    continue
                if cid in seen_ids:
                    errors.append({"code": "duplicate_chapter_id", "message": f"duplicate chapter id: {cid}"})
                    continue
                if not isinstance(ctitle, str) or not ctitle.strip():
                    errors.append({"code": "empty_chapter_title", "message": f"chapter {cid} title must be non-empty"})
                    continue
                seen_ids.add(cid)
            missing_ids = sorted(expected_ids - seen_ids)
            if missing_ids:
                errors.append({"code": "missing_chapter_ids", "message": f"missing chapter ids: {missing_ids}"})
    elif chapters_out not in ([], None):
        errors.append({"code": "unexpected_chapters", "message": "metadata.chapters must be an empty array when input has no chapters"})

    if errors:
        return None, errors
    return {
        "title": title,
        "description": description,
        "tags": tags,
        "chapters": chapters_out if isinstance(chapters_out, list) else [],
    }, []


def _verify_bundle_detailed(job_dir: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    import translate_srt as t

    try:
        manifest = verify_input_integrity(job_dir)
    except (OSError, ValueError) as error:
        return {
            "ok": False,
            "stage": "verify-bundle",
            "error_count": 1,
            "errors": [{"code": "input_integrity_error", "message": str(error)}],
        }, None

    state_path = job_dir / "work" / "review_state.json"
    if not state_path.is_file():
        return {
            "ok": False,
            "stage": "verify-bundle",
            "error_count": 1,
            "errors": [{"code": "missing_review_state", "message": "run commit-review before verify-bundle"}],
        }, None

    try:
        state = read_json_object(state_path)
    except (OSError, ValueError) as error:
        return {
            "ok": False,
            "stage": "verify-bundle",
            "error_count": 1,
            "errors": [{"code": "invalid_review_state", "message": str(error)}],
        }, None

    errors: list[dict[str, Any]] = []
    if state.get("job_identity") != manifest["job_identity"]:
        errors.append({"code": "review_state_mismatch", "message": "review_state.json does not match current job"})

    if not manifest["skip_knowledge"]:
        glossary_path = job_dir / "out" / "glossary.md"
        review_path = job_dir / "out" / "source_review.json"
        if not glossary_path.is_file() or file_sha256(glossary_path) != state.get("glossary_sha256"):
            errors.append({"code": "glossary_changed_after_commit", "message": "out/glossary.md changed after commit-review; re-run commit-review"})
        if not review_path.is_file() or file_sha256(review_path) != state.get("source_review_sha256"):
            errors.append({"code": "source_review_changed_after_commit", "message": "out/source_review.json changed after commit-review; re-run commit-review"})

    if errors:
        return {
            "ok": False,
            "stage": "verify-bundle",
            "error_count": len(errors),
            "errors": errors[:MAX_REPORTED_ERRORS],
        }, None

    try:
        transcript = _build_frozen_transcript(manifest, state["review"])
    except (OSError, ValueError) as error:
        return {
            "ok": False,
            "stage": "verify-bundle",
            "error_count": 1,
            "errors": [{"code": "frozen_transcript_error", "message": str(error)}],
        }, None

    ctx = t.TranscriptContext.from_json(
        manifest["source_json_path"],
        "",
        manifest["source_lang_code"],
        manifest["target_lang_code"],
    )
    segments_by_id = {seg.index: seg for seg in transcript.segments}
    split_enabled = bool(manifest["split_enabled"])
    mfa_enabled = bool(manifest["mfa_enabled"])
    parsed_rows: dict[int, dict[str, Any]] = {}
    total_events = 0

    for part_info in state.get("parts", []):
        input_path = job_dir / part_info["input_file"]
        output_path = job_dir / part_info["output_file"]
        if not input_path.is_file() or file_sha256(input_path) != part_info["input_sha256"]:
            errors.append({"code": "work_file_tampered", "message": f"{part_info['input_file']} was modified"})
            continue
        if not output_path.is_file():
            errors.append({"code": "missing_part_output", "message": f"{part_info['output_file']} is missing"})
            continue
        try:
            part_data = read_json_object(output_path)
        except (OSError, ValueError) as error:
            errors.append({"code": "invalid_part_json", "message": f"{part_info['output_file']}: {error}"})
            continue
        raw_items = part_data.get("items")
        if not isinstance(raw_items, list):
            errors.append({"code": "invalid_part_schema", "message": f"{part_info['output_file']} must contain an 'items' list"})
            continue

        expected_ids = list(part_info["sentence_ids"])
        expected_set = set(expected_ids)
        part_seen: set[int] = set()
        for row in raw_items:
            if not isinstance(row, dict):
                errors.append({"code": "invalid_item", "file": part_info["output_file"], "message": "each item must be a JSON object"})
                continue
            sid = row.get("id")
            if type(sid) is not int or sid not in expected_set:
                errors.append({"id": sid, "file": part_info["output_file"], "code": "unexpected_id", "message": f"unexpected sentence id {sid!r}"})
                continue
            if sid in part_seen:
                errors.append({"id": sid, "file": part_info["output_file"], "code": "duplicate_id", "message": f"duplicate sentence id {sid}"})
                continue
            part_seen.add(sid)

            segment = segments_by_id[sid]
            try:
                whole = translation_row_text(row, ctx)
            except ValueError as error:
                errors.append({"id": sid, "file": part_info["output_file"], "code": "invalid_translation", "message": str(error)})
                continue
            if _looks_like_placeholder(whole):
                errors.append({"id": sid, "file": part_info["output_file"], "code": "placeholder_translation", "message": "translation appears to be a placeholder"})
                continue

            if split_enabled:
                source_parts = row.get("source_parts")
                target_parts = row.get("target_parts")
                if not isinstance(source_parts, list) or not isinstance(target_parts, list) or not source_parts or len(source_parts) != len(target_parts):
                    errors.append({"id": sid, "file": part_info["output_file"], "code": "invalid_split", "message": "split response needs equal nonempty source_parts and target_parts"})
                    continue
                if any(not isinstance(p, str) or not p.strip() for p in [*source_parts, *target_parts]):
                    errors.append({"id": sid, "file": part_info["output_file"], "code": "invalid_split", "message": "split parts must be nonempty strings"})
                    continue
                cleaned_targets = [t._strip_speaker_labels(p) for p in target_parts]
                if any(not p or _looks_like_placeholder(p) for p in cleaned_targets):
                    errors.append({"id": sid, "file": part_info["output_file"], "code": "invalid_split", "message": "split target parts must be actual nonempty translations"})
                    continue
                try:
                    ranges = source_ranges(segment.text, source_parts, ctx.source_lang_code)
                except ValueError as error:
                    errors.append({"id": sid, "file": part_info["output_file"], "code": "source_range_error", "message": str(error)})
                    continue
                if not mfa_enabled and len(ranges) > 1:
                    try:
                        boundaries = t.source_word_boundaries(segment)
                        by_offset = {item["offset"]: item["id"] for item in boundaries}
                        cuts = [0, *[b for _a, b in ranges]]
                        if any(cut not in by_offset for cut in cuts):
                            raise ValueError("source excerpts have no reliable ASR word timing boundary")
                    except ValueError as error:
                        errors.append({"id": sid, "file": part_info["output_file"], "code": "word_boundary_error", "message": str(error)})
                        continue
                total_events += len(ranges)
                parsed_rows[sid] = {
                    "id": sid,
                    "whole": whole,
                    "source_parts": source_parts,
                    "target_parts": cleaned_targets,
                }
            else:
                total_events += 1
                parsed_rows[sid] = {"id": sid, "whole": whole}

        missing = [sid for sid in expected_ids if sid not in part_seen]
        if missing:
            errors.append({"file": part_info["output_file"], "code": "missing_ids", "message": f"missing sentence ids: {missing[:20]}"})

    metadata_obj, meta_errors = _validate_metadata_output(job_dir, manifest)
    errors.extend(meta_errors)

    if errors:
        return {
            "ok": False,
            "stage": "verify-bundle",
            "error_count": len(errors),
            "errors": errors[:MAX_REPORTED_ERRORS],
        }, None

    return (
        {
            "ok": True,
            "stage": "verify-bundle",
            "sentence_count": len(parsed_rows),
            "event_count": total_events,
            "part_count": len(state.get("parts", [])),
        },
        {
            "manifest": manifest,
            "state": state,
            "parsed_rows": parsed_rows,
            "metadata": metadata_obj,
        },
    )


def run_verify_bundle(job_dir: Path) -> dict[str, Any]:
    """Deterministic Gate 2: validate all subtitle parts and metadata before exit."""
    report, _ = _verify_bundle_detailed(job_dir)
    return report


def import_verified_bundle(
    job_dir: Path,
    source: Any,
    ctx: Any,
    adapter_identity: dict[str, Any],
    *,
    admission_guard: Callable[[], None] | None = None,
) -> ImportedHarnessBundle:
    """Independently re-verify harness deliverables and import them into project state."""
    import translate_srt as t
    from .. import windowed_mfa

    if admission_guard:
        admission_guard()
    report, verified = _verify_bundle_detailed(job_dir)
    if not report.get("ok") or verified is None:
        summary = "; ".join(err.get("message", str(err)) for err in report.get("errors", [])[:5])
        raise ValueError(f"harness deliverables failed local verification: {summary}")

    manifest = verified["manifest"]
    state = verified["state"]
    parsed_rows = verified["parsed_rows"]
    translated_metadata = verified["metadata"]

    if file_sha256(manifest["source_json_path"]) != manifest["source_json_sha256"]:
        raise ValueError("source JSON changed during harness execution")

    if admission_guard:
        admission_guard()

    glossary_text = ""
    if not manifest["skip_knowledge"]:
        raw_glossary = (job_dir / "out" / "glossary.md").read_text(encoding="utf-8", errors="replace").strip()
        glossary_text = t.ensure_local_metadata_in_glossary(raw_glossary, ctx)
        atomic_write_text(ctx.glossary, glossary_text)
    elif os.path.isfile(ctx.glossary):
        glossary_text = Path(ctx.glossary).read_text(encoding="utf-8", errors="replace").strip()

    review: dict[str, Any] | None = None
    if manifest["mfa_enabled"]:
        if manifest["skip_knowledge"]:
            review = state["review"]
        else:
            units = _units_from_manifest(manifest)
            context = {
                "backend": "harness",
                "harness": adapter_identity,
                "prompt": manifest["prompt_digests"]["glossary"],
            }
            identity = review_input_identity(units, manifest["source_lang_code"], glossary_text, context)
            if admission_guard:
                admission_guard()
            pointer_path = Path(ctx.dir) / f"{ctx.base}.source_review.json"
            review = publish_review(
                pointer_path,
                identity,
                Path(ctx.glossary),
                glossary_text,
                units,
                state["review"]["items"],
                manifest["source_lang_code"],
                provenance={
                    "provider": f"harness:{adapter_identity.get('provider', 'unknown')}",
                    "model": str(adapter_identity.get("model", "default")),
                    "prompt_sha256": str(manifest["prompt_digests"]["glossary"]),
                    "input_file_sha256": str(manifest["source_json_sha256"]),
                },
            )
        transcript, text_checkpoint = windowed_mfa.load_text_checkpoint(source, review, ctx, force=True)
    else:
        transcript = _build_frozen_transcript(manifest, state["review"])
        text_checkpoint = Path(ctx.beautified_json)

    split_enabled = bool(manifest["split_enabled"])
    prompt_digests = manifest["prompt_digests"]
    batch_artifact = transcript.raw.get("_batch_artifact")
    source_input = transcript.raw.get("_source_first_input")

    for segment in transcript.segments:
        row = parsed_rows[segment.index]
        whole = row["whole"]
        whole_key = json_sha256(
            {
                "version": HARNESS_WHOLE_VERSION,
                "source": segment.text,
                "id": segment.index,
                "prompt": prompt_digests["translate"],
                "harness": adapter_identity,
                "languages": [ctx.source_lang_code, ctx.target_lang_code],
                "project": ctx.dir,
                "input": source_input,
                "generation": batch_artifact,
            }
        )
        segment.proofread_text = ""
        segment.translation = whole
        segment.translation_key = whole_key
        segment.proofread_key = ""
        segment.split_reason = ""
        segment.split_reason_detail = ""
        log_translation(segment, ctx, whole)

        if split_enabled:
            plan_key = json_sha256(
                {
                    "version": HARNESS_SPLIT_VERSION,
                    "source": segment.text,
                    "id": segment.index,
                    "translation": whole,
                    "prompt": prompt_digests["split"],
                    "harness": adapter_identity,
                    "languages": [ctx.source_lang_code, ctx.target_lang_code],
                    "project": ctx.dir,
                    "input": source_input,
                    "generation": batch_artifact,
                }
            )
            events = split_row_events(
                {"source_parts": row["source_parts"], "target_parts": row["target_parts"]},
                segment,
                ctx,
                plan_key,
            )
            segment.split_events = events
            segment.split_status = t.SplitStatus.OK if len(events) > 1 else t.SplitStatus.UNSPLIT
            segment.event_plan_key = plan_key
            log_events(
                segment,
                ctx,
                whole,
                events,
                "split" if len(events) > 1 else "unsplit",
                "Harness split",
            )
        else:
            event = whole_event(segment, whole, whole_key)
            segment.split_events = [event]
            segment.split_status = t.SplitStatus.UNSPLIT
            segment.event_plan_key = ""
            log_events(segment, ctx, whole, [event], "unsplit", "Harness split")

    if admission_guard:
        admission_guard()
    if manifest["mfa_enabled"]:
        t.save_transcript(transcript, str(text_checkpoint))
    log(
        "INFO",
        f"Imported verified harness bundle: sentences={len(transcript.segments)} "
        f"events={sum(len(s.split_events) for s in transcript.segments)}",
        stage="harness",
    )
    return ImportedHarnessBundle(
        transcript=transcript,
        text_checkpoint=Path(text_checkpoint),
        review=review,
        translated_metadata=translated_metadata,
    )


def write_translated_metadata(ctx: Any, translated_metadata: dict[str, Any] | None, chapters: list[Chapter]) -> str | None:
    """Write target-language .description matching translate_description with exact original chapter timestamps."""
    import translate_srt as t

    if translated_metadata is None:
        return None
    metadata_header = t.read_metadata_header(ctx)
    translated_title = str(translated_metadata.get("title", "")).strip()
    translated_desc = str(translated_metadata.get("description", "")).strip()
    translated_tags = [str(tag).strip() for tag in translated_metadata.get("tags", []) if str(tag).strip()]
    chapter_output = translated_chapters(chapters, translated_metadata.get("chapters")) if chapters else []

    parts: list[str] = []
    if translated_title:
        parts.append(f"{translated_title}\n\n")
    parts.append(metadata_header)
    if translated_desc:
        parts.append(translated_desc + "\n")
    if chapter_output:
        if translated_desc:
            parts.append("\n")
        parts.append("章节：\n")
        parts.extend(f"{chapter.timecode} {chapter.title}\n" for chapter in chapter_output)
    if translated_tags:
        if translated_desc or chapter_output:
            parts.append("\n")
        parts.append(f"标签：{', '.join(translated_tags)}\n")
    atomic_write_text(ctx.target_desc, "".join(parts))
    log("INFO", f"Description: {ctx.target_desc}")
    return ctx.target_desc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="subtitle-translation _harness-tool")
    subparsers = parser.add_subparsers(dest="action", required=True)
    for action in ("commit-review", "verify-bundle"):
        sub = subparsers.add_parser(action)
        sub.add_argument("--job-dir", required=True)
    args = parser.parse_args(argv)
    job_dir = Path(args.job_dir).expanduser().resolve()
    result = run_commit_review(job_dir) if args.action == "commit-review" else run_verify_bundle(job_dir)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1
