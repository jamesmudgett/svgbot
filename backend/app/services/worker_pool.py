"""Dedicated multi-thread + multi-process worker pool for vectorization jobs.

Architecture:
- A bounded ``queue.Queue`` decouples HTTP request handling from job execution
  and applies backpressure (HTTP 503) when saturated.
- Dedicated daemon worker threads (``svgbot-worker-*``) pull jobs from the
  queue off the main FastAPI asyncio thread, perform Stage 1 I/O (URL download
  and image limit validation), and dispatch Stage 2 CPU-intensive vectorization.
- In ``execution_mode="process"`` (default), Stage 2 runs inside a dedicated
  ``ProcessPoolExecutor`` (with single-threaded OpenCV/BLAS inside each child
  process) so heavy vectorization never contends with the main Python GIL or
  event-loop CPU core. Live phase updates stream back over a multiprocessing
  queue to a lightweight relay thread.
- In ``execution_mode="thread"``, Stage 2 executes directly on the worker
  thread (still off the main thread and bounded by ``max_workers``).
"""

from __future__ import annotations

import atexit
import logging
import multiprocessing
import os
import queue
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from typing import Any, Callable, Literal

from app.config import EngineChoice, QualityTier, Settings, get_settings

logger = logging.getLogger(__name__)

ExecutionMode = Literal["process", "thread"]
ProgressCallback = Callable[[str, str, str], None]
JobCompleteCallback = Callable[[str, Any], None]
JobFailCallback = Callable[[str, str], None]
JobStartCallback = Callable[[str], None]
JobPrepareCallback = Callable[[str, bytes | None, str | None], bytes]

_STOP = object()
_WORKER_PROGRESS_QUEUE: Any = None


class QueueFullError(RuntimeError):
    """Raised when the worker queue is at capacity and cannot accept more jobs."""


def default_max_workers(configured: int = 0) -> int:
    """Resolve worker concurrency, keeping at least one CPU core free for HTTP I/O."""
    if configured and configured > 0:
        return int(configured)
    cpus = os.cpu_count() or 2
    return max(1, min(4, cpus - 1))


def _init_worker_process(progress_queue: Any) -> None:
    """Initializer run once inside each child worker process."""
    global _WORKER_PROGRESS_QUEUE
    _WORKER_PROGRESS_QUEUE = progress_queue

    # Prevent nested OpenCV/BLAS thread pools from oversubscribing CPU cores.
    for env_var in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ.setdefault(env_var, "1")
    try:
        import cv2

        cv2.setNumThreads(1)
    except Exception:
        pass


def _vectorize_in_worker_process(
    job_id: str,
    image_data: bytes,
    quality: QualityTier,
    engine: EngineChoice,
    fontless: bool,
) -> dict[str, Any]:
    """Top-level picklable entrypoint executed inside a worker process."""
    from app.services.orchestrator import vectorize_bytes

    def _emit_progress(phase: str, message: str) -> None:
        pq = _WORKER_PROGRESS_QUEUE
        if pq is None:
            return
        try:
            pq.put_nowait((job_id, phase, message))
        except Exception:
            pass

    out = vectorize_bytes(
        image_data,
        quality=quality,
        engine=engine,
        fontless=fontless,
        progress_callback=_emit_progress,
    )
    return {
        "svg": out.svg,
        "width": out.width,
        "height": out.height,
        "dino_score": out.dino_score,
        "lpips": out.lpips,
        "engine": out.engine,
        "candidates_tried": out.candidates_tried,
        "path_count": out.path_count,
        "ms": out.ms,
        "base_dino_score": out.base_dino_score,
        "refine_passes": out.refine_passes,
        "refine_coverage": out.refine_coverage,
        "candidate_scores": out.candidate_scores,
        "decision": out.decision,
        "smoothing_applied": out.smoothing_applied,
        "smoothing_method": out.smoothing_method,
        "smoothing_delta": out.smoothing_delta,
        "worker_pid": os.getpid(),
    }


@dataclass
class _WorkItem:
    job_id: str
    image_data: bytes | None
    image_url: str | None
    quality: QualityTier
    engine: EngineChoice
    fontless: bool
    prepare_fn: JobPrepareCallback
    on_start: JobStartCallback
    on_progress: ProgressCallback
    on_complete: JobCompleteCallback
    on_fail: JobFailCallback


class VectorizeWorkerPool:
    """Bounded queue + dedicated worker threads + optional ProcessPoolExecutor."""

    def __init__(
        self,
        *,
        max_workers: int = 0,
        max_queue_size: int = 64,
        execution_mode: ExecutionMode = "process",
        process_start_method: Literal["spawn", "fork", "forkserver"] = "spawn",
    ) -> None:
        self.max_workers = default_max_workers(max_workers)
        self.max_queue_size = max(1, int(max_queue_size))
        self.execution_mode: ExecutionMode = execution_mode
        self.process_start_method = process_start_method

        self._lock = threading.Lock()
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=self.max_queue_size)
        self._threads: list[threading.Thread] = []
        self._progress_thread: threading.Thread | None = None
        self._progress_queue: Any = None
        self._process_pool: ProcessPoolExecutor | None = None
        self._progress_handlers: dict[str, ProgressCallback] = {}
        self._running = False
        self._active_jobs = 0
        self._completed_jobs = 0
        self._failed_jobs = 0

    def start(self) -> None:
        """Start worker threads and (in process mode) the child process pool."""
        with self._lock:
            if self._running:
                return
            self._running = True

            if self.execution_mode == "process":
                self._init_process_pool_locked()

            self._threads = []
            for idx in range(self.max_workers):
                t = threading.Thread(
                    target=self._worker_loop,
                    name=f"svgbot-worker-{idx}",
                    daemon=True,
                )
                t.start()
                self._threads.append(t)

            logger.info(
                "VectorizeWorkerPool started (mode=%s, workers=%d, max_queue=%d)",
                self.execution_mode,
                self.max_workers,
                self.max_queue_size,
            )

    def _init_process_pool_locked(self) -> None:
        mp_ctx = multiprocessing.get_context(self.process_start_method)
        self._progress_queue = mp_ctx.Queue(maxsize=1024)
        self._process_pool = ProcessPoolExecutor(
            max_workers=self.max_workers,
            mp_context=mp_ctx,
            initializer=_init_worker_process,
            initargs=(self._progress_queue,),
        )
        self._progress_thread = threading.Thread(
            target=self._progress_relay_loop,
            args=(self._progress_queue,),
            name="svgbot-progress-relay",
            daemon=True,
        )
        self._progress_thread.start()

    def _recreate_process_pool(self) -> ProcessPoolExecutor | None:
        with self._lock:
            if not self._running or self.execution_mode != "process":
                return None
            old_pool = self._process_pool
            old_pq = self._progress_queue
            if old_pq is not None:
                try:
                    old_pq.put_nowait(None)
                except Exception:
                    pass
            if old_pool is not None:
                try:
                    old_pool.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
            self._init_process_pool_locked()
            return self._process_pool

    def _progress_relay_loop(self, pq: Any) -> None:
        while True:
            try:
                item = pq.get(timeout=0.5)
            except queue.Empty:
                with self._lock:
                    if not self._running or self._progress_queue is not pq:
                        break
                continue
            except (EOFError, OSError, ValueError):
                break

            if item is None:
                break

            try:
                job_id, phase, message = item
                with self._lock:
                    handler = self._progress_handlers.get(job_id)
                if handler is not None:
                    handler(job_id, phase, message)
            except Exception:
                logger.debug("Progress relay dropped malformed event", exc_info=True)

    def submit(
        self,
        *,
        job_id: str,
        image_data: bytes | None,
        image_url: str | None,
        quality: QualityTier,
        engine: EngineChoice,
        fontless: bool,
        prepare_fn: JobPrepareCallback,
        on_start: JobStartCallback,
        on_progress: ProgressCallback,
        on_complete: JobCompleteCallback,
        on_fail: JobFailCallback,
    ) -> None:
        """Enqueue a job for worker execution without blocking the caller."""
        if not self._running:
            self.start()

        item = _WorkItem(
            job_id=job_id,
            image_data=image_data,
            image_url=image_url,
            quality=quality,
            engine=engine,
            fontless=fontless,
            prepare_fn=prepare_fn,
            on_start=on_start,
            on_progress=on_progress,
            on_complete=on_complete,
            on_fail=on_fail,
        )
        try:
            self._queue.put_nowait(item)
        except queue.Full as exc:
            raise QueueFullError(
                f"Worker queue is full ({self.max_queue_size} queued jobs). Retry shortly."
            ) from exc

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                self._queue.task_done()
                return

            assert isinstance(item, _WorkItem)
            with self._lock:
                self._active_jobs += 1
                self._progress_handlers[item.job_id] = item.on_progress

            succeeded = False
            try:
                item.on_start(item.job_id)
                image_bytes = item.prepare_fn(
                    item.job_id, item.image_data, item.image_url
                )
                if not self._running:
                    return
                result = self._execute_vectorize(item, image_bytes)
                item.on_complete(item.job_id, result)
                succeeded = True
            except Exception as exc:
                if not self._running:
                    return
                logger.exception("Worker failed on job %s", item.job_id)
                try:
                    item.on_fail(item.job_id, str(exc))
                except Exception:
                    logger.debug("on_fail callback error for job %s", item.job_id, exc_info=True)
            finally:
                with self._lock:
                    self._active_jobs = max(0, self._active_jobs - 1)
                    self._progress_handlers.pop(item.job_id, None)
                    if succeeded:
                        self._completed_jobs += 1
                    else:
                        self._failed_jobs += 1
                self._queue.task_done()

    def _execute_vectorize(self, item: _WorkItem, image_bytes: bytes) -> dict[str, Any]:
        if self.execution_mode == "process":
            with self._lock:
                pool = self._process_pool
            if pool is None:
                pool = self._recreate_process_pool()
            if pool is not None:
                try:
                    fut = pool.submit(
                        _vectorize_in_worker_process,
                        item.job_id,
                        image_bytes,
                        item.quality,
                        item.engine,
                        item.fontless,
                    )
                    return fut.result()
                except BrokenProcessPool as exc:
                    logger.error(
                        "Worker process crashed on job %s; recreating process pool",
                        item.job_id,
                    )
                    self._recreate_process_pool()
                    raise RuntimeError("Vectorization worker process crashed") from exc

        # Thread execution mode (runs directly inside this dedicated worker thread)
        from app.services.orchestrator import vectorize_bytes

        def _on_progress(phase: str, message: str) -> None:
            item.on_progress(item.job_id, phase, message)

        out = vectorize_bytes(
            image_bytes,
            quality=item.quality,
            engine=item.engine,
            fontless=item.fontless,
            progress_callback=_on_progress,
        )
        return {
            "svg": out.svg,
            "width": out.width,
            "height": out.height,
            "dino_score": out.dino_score,
            "lpips": out.lpips,
            "engine": out.engine,
            "candidates_tried": out.candidates_tried,
            "path_count": out.path_count,
            "ms": out.ms,
            "base_dino_score": out.base_dino_score,
            "refine_passes": out.refine_passes,
            "refine_coverage": out.refine_coverage,
            "candidate_scores": out.candidate_scores,
            "decision": out.decision,
            "smoothing_applied": out.smoothing_applied,
            "smoothing_method": out.smoothing_method,
            "smoothing_delta": out.smoothing_delta,
            "worker_pid": os.getpid(),
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            alive_threads = sum(1 for t in self._threads if t.is_alive())
            return {
                "running": self._running,
                "execution_mode": self.execution_mode,
                "max_workers": self.max_workers,
                "worker_threads": alive_threads,
                "active_jobs": self._active_jobs,
                "queued_jobs": self._queue.qsize(),
                "max_queue_size": self.max_queue_size,
                "completed_jobs": self._completed_jobs,
                "failed_jobs": self._failed_jobs,
            }

    def shutdown(self, *, wait: bool = True, timeout: float = 5.0) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            threads = list(self._threads)
            pool = self._process_pool
            pq = self._progress_queue
            progress_thread = self._progress_thread
            self._threads = []
            self._process_pool = None
            self._progress_queue = None
            self._progress_thread = None

        # Drain pending stop sentinels without deadlocking if queue was full.
        for _ in threads:
            try:
                self._queue.put_nowait(_STOP)
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                    self._queue.put_nowait(_STOP)
                except Exception:
                    pass

        if pq is not None:
            try:
                pq.put_nowait(None)
            except Exception:
                pass

        if pool is not None:
            if not wait:
                processes = getattr(pool, "_processes", None)
                if isinstance(processes, dict):
                    for proc in list(processes.values()):
                        try:
                            if proc.is_alive():
                                proc.terminate()
                        except Exception:
                            pass
            try:
                pool.shutdown(wait=wait, cancel_futures=not wait)
            except Exception:
                logger.debug("ProcessPoolExecutor shutdown raised", exc_info=True)

        if wait:
            for t in threads:
                t.join(timeout=timeout)
            if progress_thread is not None:
                progress_thread.join(timeout=min(2.0, timeout))

        if pq is not None:
            try:
                pq.close()
                pq.join_thread()
            except Exception:
                pass


_pool_lock = threading.Lock()
_default_pool: VectorizeWorkerPool | None = None


def get_worker_pool(settings: Settings | None = None) -> VectorizeWorkerPool:
    """Return the process-wide worker pool singleton, creating it lazily."""
    global _default_pool
    with _pool_lock:
        if _default_pool is None:
            cfg = settings or get_settings()
            _default_pool = VectorizeWorkerPool(
                max_workers=cfg.worker_max_workers,
                max_queue_size=cfg.worker_max_queue_size,
                execution_mode=cfg.worker_execution_mode,
                process_start_method=cfg.worker_process_start_method,
            )
        return _default_pool


def start_worker_pool(settings: Settings | None = None) -> VectorizeWorkerPool:
    pool = get_worker_pool(settings=settings)
    pool.start()
    return pool


def shutdown_worker_pool(*, wait: bool = True) -> None:
    global _default_pool
    with _pool_lock:
        pool = _default_pool
        _default_pool = None
    if pool is not None:
        pool.shutdown(wait=wait)


def reset_worker_pool(pool: VectorizeWorkerPool | None = None) -> VectorizeWorkerPool | None:
    """Replace the active worker pool (intended for tests)."""
    global _default_pool
    with _pool_lock:
        old = _default_pool
        _default_pool = pool
    if old is not None and old is not pool:
        old.shutdown(wait=True)
    return _default_pool


atexit.register(lambda: shutdown_worker_pool(wait=False))
