"""Tests for the dedicated multi-thread + multi-process vectorization worker pool."""

from __future__ import annotations

import os
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.discovery import router as discovery_router
from app.api.jobs import router as jobs_router
from app.config import Settings
from app.services import jobs as job_service
from app.services.worker_pool import (
    QueueFullError,
    VectorizeWorkerPool,
    reset_worker_pool,
)


def _wait_for_job(job_id: str, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = job_service.get_job(job_id)
        if st is not None and st.status in ("completed", "failed"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


def test_worker_pool_runs_off_main_thread_and_in_child_process(logo_png: bytes):
    """Stage 1 runs on a named worker thread and Stage 2 executes in a child OS process."""
    pool = VectorizeWorkerPool(
        max_workers=2,
        max_queue_size=8,
        execution_mode="process",
        process_start_method="spawn",
    )
    pool.start()
    try:
        main_tid = threading.get_ident()
        main_pid = os.getpid()
        observed: dict[str, object] = {}
        phases: list[str] = []
        done = threading.Event()

        def prepare(job_id: str, data: bytes | None, url: str | None) -> bytes:
            observed["prepare_tid"] = threading.get_ident()
            observed["prepare_thread_name"] = threading.current_thread().name
            assert data is not None
            return data

        def on_start(job_id: str) -> None:
            observed["started"] = True

        def on_progress(job_id: str, phase: str, msg: str) -> None:
            phases.append(phase)

        def on_complete(job_id: str, out: dict) -> None:
            observed["worker_pid"] = out["worker_pid"]
            observed["svg"] = out["svg"]
            done.set()

        def on_fail(job_id: str, err: str) -> None:
            observed["error"] = err
            done.set()

        pool.submit(
            job_id="job-proc-test",
            image_data=logo_png,
            image_url=None,
            quality="standard",
            engine="vtracer",
            fontless=True,
            prepare_fn=prepare,
            on_start=on_start,
            on_progress=on_progress,
            on_complete=on_complete,
            on_fail=on_fail,
        )

        assert done.wait(timeout=20.0), "Worker process job timed out"
        assert "error" not in observed, f"Unexpected failure: {observed.get('error')}"
        assert observed["prepare_tid"] != main_tid
        assert str(observed["prepare_thread_name"]).startswith("svgbot-worker-")
        assert observed["worker_pid"] != main_pid
        assert "<svg" in str(observed["svg"])
        assert len(phases) >= 1, "Progress relay should forward child process phases"
    finally:
        pool.shutdown(wait=True)


def test_worker_pool_bounds_concurrency_and_queues_overflow(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    """Worker threads limit active concurrency to max_workers and pull queued jobs in turn."""
    pool = VectorizeWorkerPool(
        max_workers=2,
        max_queue_size=10,
        execution_mode="thread",
    )
    pool.start()
    reset_worker_pool(pool)

    lock = threading.Lock()
    active = 0
    peak_active = 0
    worker_threads_seen: set[str] = set()

    def slow_vectorize(image_data, **kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            worker_threads_seen.add(threading.current_thread().name)
        try:
            time.sleep(0.18)
            from app.services.orchestrator import VectorizeOutput

            return VectorizeOutput(
                svg='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"/>',
                width=64,
                height=64,
                dino_score=0.95,
                lpips=0.95,
                engine="vtracer",
                candidates_tried=1,
                path_count=1,
                ms=180,
                base_dino_score=0.95,
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr("app.services.orchestrator.vectorize_bytes", slow_vectorize)

    try:
        job_ids = [
            job_service.create_job(
                image_data=logo_png,
                quality="standard",
                engine="vtracer",
                fontless=True,
            )
            for _ in range(5)
        ]

        # Wait for all 5 jobs to finish
        for jid in job_ids:
            st = _wait_for_job(jid, timeout=10.0)
            assert st.status == "completed", st.error

        assert peak_active == 2, f"Expected concurrency capped at 2, got {peak_active}"
        assert len(worker_threads_seen) == 2
        assert all(name.startswith("svgbot-worker-") for name in worker_threads_seen)
        stats = pool.stats()
        assert stats["completed_jobs"] == 5
        assert stats["failed_jobs"] == 0
        assert stats["active_jobs"] == 0
        assert stats["queued_jobs"] == 0
    finally:
        reset_worker_pool(None)


def test_worker_pool_queue_full_returns_503_with_retry_after(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    """When workers and queue are saturated, POST /api/vectorize returns HTTP 503."""
    release = threading.Event()
    started = threading.Event()

    def blocking_vectorize(image_data, **kwargs):
        started.set()
        release.wait(timeout=10.0)
        from app.services.orchestrator import VectorizeOutput

        return VectorizeOutput(
            svg='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"/>',
            width=64,
            height=64,
            dino_score=0.95,
            lpips=0.95,
            engine="vtracer",
            candidates_tried=1,
            path_count=1,
            ms=10,
            base_dino_score=0.95,
        )

    monkeypatch.setattr("app.services.orchestrator.vectorize_bytes", blocking_vectorize)

    pool = VectorizeWorkerPool(
        max_workers=1,
        max_queue_size=1,
        execution_mode="thread",
    )
    pool.start()
    reset_worker_pool(pool)

    settings = Settings(payments_enabled=False)
    monkeypatch.setattr("app.api.deps.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.jobs.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.discovery.get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(discovery_router)
    app.include_router(jobs_router)
    client = TestClient(app)

    try:
        # Job 1 occupies the single active worker thread
        r1 = client.post(
            "/api/vectorize",
            files={"file": ("logo.png", logo_png, "image/png")},
            data={"quality": "standard", "engine": "vtracer"},
        )
        assert r1.status_code == 200
        assert started.wait(timeout=5.0)

        # Job 2 fills the single queue slot
        r2 = client.post(
            "/api/vectorize",
            files={"file": ("logo.png", logo_png, "image/png")},
            data={"quality": "standard", "engine": "vtracer"},
        )
        assert r2.status_code == 200

        # Job 3 overflows the bounded queue -> fast 503 with Retry-After
        r3 = client.post(
            "/api/vectorize",
            files={"file": ("logo.png", logo_png, "image/png")},
            data={"quality": "standard", "engine": "vtracer"},
        )
        assert r3.status_code == 503
        assert r3.headers.get("retry-after") == "5"

        # /health must remain immediately responsive while the worker is blocked
        t0 = time.monotonic()
        h = client.get("/health")
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert h.status_code == 200
        assert elapsed_ms < 500.0
        w = h.json()["workers"]
        assert w["running"] is True
        assert w["max_workers"] == 1
        assert w["active_jobs"] == 1
        assert w["queued_jobs"] == 1
        assert w["max_queue_size"] == 1
    finally:
        release.set()
        reset_worker_pool(None)
