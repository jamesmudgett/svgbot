"""Thread-safe job store backed by the dedicated VectorizeWorkerPool."""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import BackgroundTasks

from app.config import EngineChoice, QualityTier, get_settings
from app.models.schemas import (
    CandidateScore,
    JobMetrics,
    JobPhase,
    JobResult,
    JobStatusResponse,
)
from app.services import url_fetch
from app.services.preprocess import ImageTooLargeError, validate_image_limits
from app.services.worker_pool import QueueFullError, get_worker_pool

logger = logging.getLogger(__name__)


@dataclass
class _Job:
    job_id: str
    status: str = "queued"
    phase: JobPhase = "queued"
    progress: str = "Queued"
    result: JobResult | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


_store_lock = threading.Lock()
_store: dict[str, _Job] = {}


def _prune_expired_jobs_locked(ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)
    expired = [
        jid
        for jid, j in _store.items()
        if j.status in ("completed", "failed") and j.created_at < cutoff
    ]
    for jid in expired:
        _store.pop(jid, None)


def _prepare_job_bytes(
    job_id: str,
    image_data: bytes | None,
    image_url: str | None,
) -> bytes:
    """Stage 1 (runs inside a worker thread): fetch URL if needed and validate limits."""
    settings = get_settings()
    if image_data is None:
        if not image_url:
            raise ValueError("Missing image_data and image_url")
        _on_progress(job_id, "fetching", "Downloading image")
        try:
            image_data = url_fetch.fetch_image(
                image_url, max_bytes=settings.max_upload_bytes
            )
        except url_fetch.UrlFetchError as exc:
            raise RuntimeError(str(exc)) from exc

    try:
        validate_image_limits(image_data, settings)
    except ImageTooLargeError as exc:
        raise RuntimeError(str(exc)) from exc

    return image_data


def _on_start(job_id: str) -> None:
    with _store_lock:
        job = _store.get(job_id)
        if job is not None:
            job.status = "running"


def _on_progress(job_id: str, phase: str, message: str) -> None:
    with _store_lock:
        job = _store.get(job_id)
        if job is not None and job.status not in ("completed", "failed"):
            job.phase = phase  # type: ignore[assignment]
            job.progress = message


def _on_complete(job_id: str, out: dict[str, Any]) -> None:
    result = JobResult(
        svg=out["svg"],
        width=out["width"],
        height=out["height"],
        metrics=JobMetrics(
            dino_score=out["dino_score"],
            lpips=out["lpips"],
            engine=out["engine"],
            candidates_tried=out["candidates_tried"],
            path_count=out["path_count"],
            ms=out["ms"],
            base_dino_score=out["base_dino_score"],
            refine_passes=out["refine_passes"],
            refine_coverage=out["refine_coverage"],
            candidate_scores=[CandidateScore(**c) for c in out["candidate_scores"]],
            decision=out["decision"],
            smoothing_applied=out["smoothing_applied"],
            smoothing_method=out["smoothing_method"],
            smoothing_delta=out["smoothing_delta"],
        ),
    )
    with _store_lock:
        job = _store.get(job_id)
        if job is not None:
            job.result = result
            job.status = "completed"
            job.phase = "done"
            job.progress = "Done"


def _on_fail(job_id: str, error_message: str) -> None:
    with _store_lock:
        job = _store.get(job_id)
        if job is not None:
            job.status = "failed"
            job.phase = "failed"
            job.error = error_message
            job.progress = "Failed"


def create_job(
    background_tasks: BackgroundTasks | None = None,
    *,
    image_data: bytes | None = None,
    image_url: str | None = None,
    quality: QualityTier,
    engine: EngineChoice,
    fontless: bool,
) -> str:
    """Enqueue a vectorization job onto the dedicated worker pool.

    ``background_tasks`` is accepted for signature backwards compatibility and is
    intentionally unused so heavy work never runs on FastAPI's request threadpool.
    Raises ``QueueFullError`` when the bounded queue is at capacity.
    """
    del background_tasks
    if image_data is None and not image_url:
        raise ValueError("create_job requires either image_data or image_url")

    settings = get_settings()
    job_id = str(uuid.uuid4())
    job = _Job(job_id=job_id)

    with _store_lock:
        _prune_expired_jobs_locked(settings.job_ttl_seconds)
        _store[job_id] = job

    pool = get_worker_pool()
    try:
        pool.submit(
            job_id=job_id,
            image_data=image_data,
            image_url=image_url,
            quality=quality,
            engine=engine,
            fontless=fontless,
            prepare_fn=_prepare_job_bytes,
            on_start=_on_start,
            on_progress=_on_progress,
            on_complete=_on_complete,
            on_fail=_on_fail,
        )
    except QueueFullError:
        with _store_lock:
            _store.pop(job_id, None)
        raise

    return job_id


def get_job(job_id: str) -> JobStatusResponse | None:
    with _store_lock:
        job = _store.get(job_id)
        if not job:
            return None
        return JobStatusResponse(
            job_id=job.job_id,
            status=job.status,  # type: ignore[arg-type]
            phase=job.phase,
            progress=job.progress,
            result=job.result,
            error=job.error,
        )
