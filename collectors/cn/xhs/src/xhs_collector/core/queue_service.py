import json
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..contract import Code, CollectorError
from ..platform.secrets import redact
from ..providers.llm_openai import OpenAICompatibleProvider
from ..store import db
from .output_service import OutputService
from .quality_gate import (
    KINDS, NOTE_ID, evaluate_sections, note_url, private_url_value, without_private_value,
)

_ALLOWED_SUMMARY_SOURCES = {"workbuddy", "api_fallback", "openai_compat", "manual"}
DEFAULT_MAX_ATTEMPTS = 3
_SUMMARY_REASONS = {
    "SUMMARY_DISABLED", "LLM_NOT_CONFIGURED", "LLM_AUTH_MISSING", "LLM_HTTP_ERROR",
    "LLM_TIMEOUT", "LLM_EMPTY_RESPONSE", "LLM_INVALID_JSON", "MULTIMODAL_INPUT_EMPTY",
    "VIDEO_TOO_LARGE", "STAGING_MEDIA_MISSING",
}


def resolve_staging_dir(staging_root: Path, staging_dir: str):
    if not staging_dir or not NOTE_ID.fullmatch(staging_dir):
        return None
    base = staging_root.resolve()
    candidate = staging_root / staging_dir
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(base) or resolved == base:
        return None
    return resolved


def resolve_staging_images(staging_root: Path, staging_dir: str, image_names):
    directory = resolve_staging_dir(staging_root, staging_dir)
    if directory is None or not directory.is_dir():
        return []
    resolved = []
    for name in image_names or ():
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
            continue
        candidate = directory / name
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            real = candidate.resolve()
        except OSError:
            continue
        if real.is_relative_to(directory):
            resolved.append(real)
    return resolved


def resolve_staging_video(staging_root: Path, staging_dir: str, video_name: str):
    if not isinstance(video_name, str) or not video_name or "/" in video_name or "\\" in video_name or video_name in (".", ".."):
        return None
    directory = resolve_staging_dir(staging_root, staging_dir)
    if directory is None or not directory.is_dir():
        return None
    candidate = directory / video_name
    if candidate.is_symlink() or not candidate.is_file():
        return None
    try:
        real = candidate.resolve()
    except OSError:
        return None
    return real if real.is_relative_to(directory) else None


def cleanup_staging(staging_root: Path, staging_dir: str) -> bool:
    directory = resolve_staging_dir(staging_root, staging_dir)
    if directory is None or not directory.exists():
        return False
    try:
        shutil.rmtree(directory)
        return True
    except OSError:
        return False


def _parse_image_names(raw_value):
    if isinstance(raw_value, (list, tuple)):
        return list(raw_value)
    if not isinstance(raw_value, str) or not raw_value.strip():
        return []
    try:
        parsed = json.loads(raw_value)
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def _sanitize_text(text, note, url=""):
    cleaned = text or ""
    for private in (note["xsec_token"], private_url_value(url)):
        cleaned = without_private_value(cleaned, private)
    return redact(cleaned)


class QueueService:
    def __init__(self, config, conn, *, summary_provider=None, now_fn=None):
        self.config = config
        self.conn = conn
        self.profile = config.paths.profile
        self.staging_root = config.paths.staging
        self.output = OutputService(config, conn)
        self.summary = (
            OpenAICompatibleProvider(config.values)
            if summary_provider is None else summary_provider
        )
        self.now = (lambda: datetime.now(timezone.utc)) if now_fn is None else now_fn

    def _now_iso(self):
        return self.now().astimezone(timezone.utc).isoformat(timespec="seconds")

    def _mark_failed(self, note_id, reason, *, max_attempts=DEFAULT_MAX_ATTEMPTS, attempts_override=None, staging_dir=""):
        with self.conn:
            attempts = db.mark_summary_queue_failed(
                self.conn,
                self.profile,
                note_id,
                reason,
                now=self._now_iso(),
                attempts_override=attempts_override,
            )
            if attempts >= max_attempts:
                self.conn.execute(
                    "UPDATE content_state SET quality_status = 'needs_review' WHERE profile = ? AND note_id = ? AND quality_status != 'done'",
                    (self.profile, note_id),
                )
        if attempts >= max_attempts:
            cleanup_staging(self.staging_root, staging_dir or note_id)
        return attempts

    def export_tasks(self, *, limit=None, include_failed=False, claim=False, max_attempts=DEFAULT_MAX_ATTEMPTS):
        statuses = ("pending", "failed") if include_failed else ("pending",)
        rows = db.list_summary_queue(
            self.conn,
            self.profile,
            statuses=statuses,
            limit=limit,
            max_attempts=max_attempts if include_failed else None,
        )
        tasks = []
        for row in rows:
            names = _parse_image_names(row["image_paths"])
            images = resolve_staging_images(self.staging_root, row["staging_dir"], names)
            video_name = row["video_path"] if "video_path" in row.keys() else ""
            video = resolve_staging_video(self.staging_root, row["staging_dir"], video_name)
            tasks.append({
                "note_id": row["note_id"],
                "note_type": row["note_type"],
                "title": redact(row["title"]),
                "author": redact(row["author"]),
                "collected_at": redact(row["collected_at"]),
                "url": note_url(row["note_id"]),
                "raw_text": _sanitize_text(row["raw_text"], row),
                "raw_source": row["raw_source"],
                "image_paths": [str(path) for path in images],
                "video_path": str(video) if video else None,
                "recommended_model": "GLM-5.3-Flash" if video else "deepseek-v4.1-flash",
                "enqueued_at": row["enqueued_at"],
                "attempts": row["attempts"],
                "status": "processing" if claim else row["status"],
            })
        if claim and tasks:
            with self.conn:
                db.claim_summary_queue(
                    self.conn, self.profile, [t["note_id"] for t in tasks], now=self._now_iso(),
                )
        return {"count": len(tasks), "tasks": tasks}

    def _save_completed(self, note, raw_text, summary, *, raw_source, summary_source, ai_model, staging_dir=""):
        path = note["document_path"] or self.output.find_draft(note)
        document, actual_hash = self.output.read_draft_with_digest(path) if path else (None, None)
        previous = note["draft_md"] if path == note["document_path"] else None
        if document:
            if document.fields["note_id"] != note["note_id"]:
                raise CollectorError(Code.PERSIST_FAILED, "DOCUMENT_NOTE_ID_MISMATCH")
            if previous is None:
                previous = actual_hash
        elif path and previous:
            raise CollectorError(Code.PERSIST_FAILED, "DOCUMENT_PATH_MISSING")

        fields = dict(document.fields) if document else {}
        for field in ("title", "author", "collected_at"):
            fields[field] = fields.get(field) or note[field]
        fields.setdefault("kind", KINDS[note["note_type"]])
        fields.update(ai_model=redact(ai_model), generated_at=self._now_iso())

        quality = evaluate_sections(note["note_type"], raw_text, summary)
        if quality.status != "done":
            return False, "QUALITY_GATE_FAILED"

        if not path:
            path = self.output.allocate_draft(note)
        self.output.save_draft(
            note, path, fields, quality, previous=previous,
            raw_source=raw_source or note["raw_source"] or "local_md",
            summary_source=summary_source,
            preamble=document.preamble if document else "",
            reset_fail=True,
        )
        updated = db.content_record(self.conn, self.profile, note["note_id"])
        if updated["quality_status"] != "done":
            return False, "QUALITY_GATE_FAILED"

        with self.conn:
            db.mark_summary_queue_done(self.conn, self.profile, note["note_id"], now=self._now_iso())
        cleanup_staging(self.staging_root, staging_dir or note["note_id"])
        return True, None

    def apply_results(self, items, metrics):
        if not isinstance(items, list):
            raise CollectorError(Code.CONFIG_INVALID, "INVALID_QUEUE_PAYLOAD")
        metrics.update(processed=0, succeeded=0, failed=0, skipped=0)
        reasons = Counter()
        metrics["reasons"] = reasons
        if self.output.resume():
            metrics["resumed_publication"] = True
        if items:
            self.output.preflight_ledgers()

        try:
            for entry in items:
                metrics["processed"] += 1
                if not isinstance(entry, dict):
                    metrics["failed"] += 1
                    reasons["INVALID_ITEM"] += 1
                    continue
                note_id = entry.get("note_id")
                if not isinstance(note_id, str) or not NOTE_ID.fullmatch(note_id):
                    metrics["failed"] += 1
                    reasons["INVALID_NOTE_ID"] += 1
                    continue
                note = db.content_record(self.conn, self.profile, note_id)
                if note is None:
                    metrics["failed"] += 1
                    reasons["NOTE_NOT_FOUND"] += 1
                    continue
                queue_item = db.summary_queue_item(self.conn, self.profile, note_id)
                if queue_item is not None and queue_item["status"] == "done":
                    metrics["skipped"] += 1
                    continue
                summary = entry.get("summary")
                if not isinstance(summary, str) or not summary.strip():
                    metrics["failed"] += 1
                    reasons["EMPTY_SUMMARY"] += 1
                    if queue_item is not None:
                        self._mark_failed(
                            note_id, "EMPTY_SUMMARY", staging_dir=queue_item["staging_dir"],
                        )
                    continue

                raw_text = entry.get("raw_text")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    if queue_item is not None and queue_item["raw_text"]:
                        raw_text = queue_item["raw_text"]
                    else:
                        path = note["document_path"] or self.output.find_draft(note)
                        document = self.output.read_draft(path) if path else None
                        raw_text = document.raw_text if document else ""

                summary_source = entry.get("summary_source") or "workbuddy"
                if summary_source not in _ALLOWED_SUMMARY_SOURCES:
                    metrics["failed"] += 1
                    reasons["INVALID_SUMMARY_SOURCE"] += 1
                    continue
                default_model = "GLM-5.3-Flash" if note["note_type"] == "video" else "deepseek-v4.1-flash"
                ai_model = entry.get("ai_model") or default_model
                if not isinstance(ai_model, str) or not ai_model.strip():
                    ai_model = default_model

                safe_raw = _sanitize_text(raw_text, note)
                safe_summary = _sanitize_text(summary, note)
                raw_source = (queue_item["raw_source"] if queue_item else None) or note["raw_source"] or "direct_vlm"
                staging_dir = queue_item["staging_dir"] if queue_item else note_id
                ok, reason = self._save_completed(
                    note, safe_raw, safe_summary,
                    raw_source=raw_source, summary_source=summary_source, ai_model=ai_model,
                    staging_dir=staging_dir,
                )
                if ok:
                    metrics["succeeded"] += 1
                else:
                    metrics["failed"] += 1
                    reasons[reason] += 1
                    if queue_item is not None:
                        self._mark_failed(note_id, reason, staging_dir=staging_dir)
        finally:
            self.output.flush()
        if metrics["failed"]:
            raise CollectorError(Code.PARTIAL_SUCCESS, "QUEUE_APPLY_INCOMPLETE")

    def fallback_api(
        self,
        metrics,
        *,
        stale_minutes=60,
        limit=None,
        include_failed=False,
        max_attempts=DEFAULT_MAX_ATTEMPTS,
    ):
        metrics.update(processed=0, succeeded=0, failed=0, api_calls=0)
        reasons = Counter()
        metrics["reasons"] = reasons
        if self.output.resume():
            metrics["resumed_publication"] = True

        statuses = ("pending", "failed") if include_failed else ("pending",)
        stale_before = None
        if stale_minutes > 0:
            stale_before = (
                self.now().astimezone(timezone.utc) - timedelta(minutes=stale_minutes)
            ).isoformat(timespec="seconds")
        rows = db.list_summary_queue(
            self.conn,
            self.profile,
            statuses=statuses,
            limit=limit,
            stale_before=stale_before,
            include_expired_processing=True,
            max_attempts=max_attempts,
        )
        if not rows:
            return
        self.output.preflight_ledgers()

        try:
            for row in rows:
                metrics["processed"] += 1
                note_id = row["note_id"]
                note = db.content_record(self.conn, self.profile, note_id)
                if note is None:
                    metrics["failed"] += 1
                    reasons["NOTE_NOT_FOUND"] += 1
                    continue
                names = _parse_image_names(row["image_paths"])
                images = resolve_staging_images(self.staging_root, row["staging_dir"], names)
                video_name = row["video_path"] if "video_path" in row.keys() else ""
                video = resolve_staging_video(self.staging_root, row["staging_dir"], video_name)
                if (bool(video_name) and video is None) or (bool(names) and not images):
                    metrics["failed"] += 1
                    reasons["STAGING_MEDIA_MISSING"] += 1
                    self._mark_failed(
                        note_id,
                        "STAGING_MEDIA_MISSING",
                        max_attempts=max_attempts,
                        staging_dir=row["staging_dir"],
                    )
                    continue

                safe_raw = _sanitize_text(row["raw_text"], row)
                if video is not None:
                    result = self.summary.extract_and_summarize_video(
                        safe_raw, video, title=row["title"], author=row["author"],
                        allow_queue_fallback=True,
                    )
                    if result.sent or result.status == "ok":
                        metrics["api_calls"] += 1
                    if result.status != "ok":
                        reason = result.reason if result.reason in _SUMMARY_REASONS else "SUMMARY_QUALITY_FAILED"
                        metrics["failed"] += 1
                        reasons[reason] += 1
                        self._mark_failed(
                            note_id,
                            reason,
                            max_attempts=max_attempts,
                            attempts_override=max_attempts if reason == "VIDEO_TOO_LARGE" else None,
                            staging_dir=row["staging_dir"],
                        )
                        continue
                    final_raw, final_summary, model = result.raw_text, result.summary, result.model
                elif images:
                    result = self.summary.extract_and_summarize(
                        safe_raw, images, title=row["title"], author=row["author"],
                        allow_queue_fallback=True,
                    )
                    if result.sent or result.status == "ok":
                        metrics["api_calls"] += 1
                    if result.status != "ok":
                        reason = result.reason if result.reason in _SUMMARY_REASONS else "SUMMARY_QUALITY_FAILED"
                        metrics["failed"] += 1
                        reasons[reason] += 1
                        self._mark_failed(
                            note_id,
                            reason,
                            max_attempts=max_attempts,
                            staging_dir=row["staging_dir"],
                        )
                        continue
                    final_raw, final_summary, model = result.raw_text, result.summary, result.model
                else:
                    result = self.summary.summarize(safe_raw, allow_queue_fallback=True)
                    if result.sent or result.status == "ok":
                        metrics["api_calls"] += 1
                    if result.status != "ok":
                        reason = result.reason if result.reason in _SUMMARY_REASONS else "SUMMARY_QUALITY_FAILED"
                        metrics["failed"] += 1
                        reasons[reason] += 1
                        self._mark_failed(
                            note_id,
                            reason,
                            max_attempts=max_attempts,
                            staging_dir=row["staging_dir"],
                        )
                        continue
                    final_raw, final_summary, model = safe_raw, result.text, result.model

                ok, reason = self._save_completed(
                    note, _sanitize_text(final_raw, note), _sanitize_text(final_summary, note),
                    raw_source=row["raw_source"] or "direct_vlm",
                    summary_source="api_fallback",
                    ai_model=model or self.config.values["llm"]["model"] or "openai_compat",
                    staging_dir=row["staging_dir"],
                )
                if ok:
                    metrics["succeeded"] += 1
                else:
                    metrics["failed"] += 1
                    reasons[reason] += 1
                    self._mark_failed(
                        note_id,
                        reason,
                        max_attempts=max_attempts,
                        staging_dir=row["staging_dir"],
                    )
        finally:
            self.output.flush()
        if metrics["failed"]:
            raise CollectorError(Code.PARTIAL_SUCCESS, "QUEUE_FALLBACK_INCOMPLETE")
