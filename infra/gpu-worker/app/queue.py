"""Priority-queued, single-resident 3GB VRAM GPU inference scheduler."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any
import uuid

from app.config import RuntimeSettings, RuntimeSettingsStore
from app.models import ModelRegistry
from app.models.base import JobCancelledError, release_torch_cuda_cache
from app.schemas import PriorityLevel

_logger = logging.getLogger(__name__)

PRIORITY_VALUES: dict[PriorityLevel, int] = {
    "high": 100,
    "normal": 50,
    "low": 10,
}

DEFAULT_MAX_AFFINITY_STREAK = 4


class SchedulerError(RuntimeError):
    """Base error for GPU scheduler failures."""


class QueueFullError(SchedulerError):
    """Raised when the inference queue reaches max_queue_size."""


class SchedulerUnavailableError(SchedulerError):
    """Raised when the scheduler is stopped or shutting down."""


class UnknownModelError(ValueError):
    """Raised when a request targets an unregistered model ID."""


class JobTimeoutError(TimeoutError):
    """Raised when a queued or running job exceeds its request timeout."""


@dataclass
class _ModelStats:
    requests: int = 0
    errors: int = 0
    total_latency_ms: float = 0.0
    last_latency_ms: float | None = None

    @property
    def avg_latency_ms(self) -> float:
        if self.requests <= 0:
            return 0.0
        return round(self.total_latency_ms / self.requests, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "errors": self.errors,
            "avg_latency_ms": self.avg_latency_ms,
            "last_latency_ms": round(self.last_latency_ms, 2) if self.last_latency_ms is not None else None,
        }


@dataclass
class _QueuedJob:
    job_id: str
    seq: int
    model_id: str
    operation: str
    payload: dict[str, Any]
    priority: PriorityLevel
    priority_value: int
    enqueued_at: float
    future: asyncio.Future[Any]
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    started: bool = False


def _sanitize_error_summary(raw: str, max_len: int = 200) -> str:
    cleaned = "".join(ch if ch.isprintable() else " " for ch in raw.replace("\r", " ").replace("\n", " "))
    compact = " ".join(cleaned.split())
    if len(compact) > max_len:
        return compact[: max_len - 3] + "..."
    return compact


class GpuScheduler:
    """Single-resident GPU scheduler with priority tiers, anti-thrashing cooldown,
    starvation-bounded same-priority model affinity, and idle VRAM unloading.
    """

    def __init__(
        self,
        *,
        registry: ModelRegistry,
        settings_store: RuntimeSettingsStore,
        default_timeout_seconds: float = 60.0,
        max_affinity_streak: int = DEFAULT_MAX_AFFINITY_STREAK,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._settings_store = settings_store
        self._default_timeout_seconds = default_timeout_seconds
        self._max_affinity_streak = max(1, int(max_affinity_streak))
        self._clock = clock

        self._queue: list[_QueuedJob] = []
        self._seq: int = 0
        self._wakeup = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._started: bool = False
        self._stopping: bool = False

        # Single-resident VRAM tracking.
        self._loaded_model: str | None = None
        self._loaded_device: str | None = None
        self._loaded_requested_device: str | None = None
        self._active_job_obj: _QueuedJob | None = None
        self._active_job_meta: dict[str, Any] | None = None

        # Cooldown, affinity, and idle tracking.
        self._last_high_completed_at: float | None = None
        self._cooldown_model: str | None = None
        self._last_activity_at: float = self._clock()
        self._affinity_streak: dict[int, int] = {100: 0, 50: 0, 10: 0}

        # Telemetry.
        self._total_requests: int = 0
        self._total_swaps: int = 0
        self._last_error: str | None = None
        self._model_stats: dict[str, _ModelStats] = {
            adapter.model_id: _ModelStats() for adapter in self._registry.all_models()
        }

        self._settings_store.add_listener(self._on_settings_changed)

    @property
    def registry(self) -> ModelRegistry:
        return self._registry

    @property
    def settings_store(self) -> RuntimeSettingsStore:
        return self._settings_store

    def _on_settings_changed(self, _updated: RuntimeSettings) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wakeup.set)
            except RuntimeError:
                pass

    async def start(self) -> None:
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        self._stopping = False
        self._started = True
        self._last_activity_at = self._clock()
        self._wakeup.clear()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="gpu-scheduler")

    def begin_drain(self) -> None:
        """Immediately stop accepting new jobs, reject queued waiters, and signal any active job."""
        self._stopping = True
        pending = list(self._queue)
        self._queue.clear()
        for job in pending:
            job.cancelled = True
            job.cancel_event.set()
            if not job.future.done():
                job.future.set_exception(SchedulerUnavailableError("GPU worker is shutting down."))
        if self._active_job_obj is not None:
            self._active_job_obj.cancel_event.set()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wakeup.set)
            except RuntimeError:
                pass
        else:
            self._wakeup.set()

    async def stop(self) -> None:
        if not self._started:
            return
        self.begin_drain()

        task = self._worker_task
        self._worker_task = None
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._started = False

    def _purge_cancelled_locked(self) -> None:
        if not self._queue:
            return
        self._queue = [j for j in self._queue if not j.cancelled and not j.future.done()]

    def _cooldown_remaining(self, now: float, settings: RuntimeSettings) -> float:
        if (
            self._loaded_model is None
            or self._loaded_model != self._cooldown_model
            or self._loaded_requested_device != settings.device
            or self._last_high_completed_at is None
            or settings.high_cooldown_seconds <= 0
        ):
            return 0.0
        remaining = (self._last_high_completed_at + float(settings.high_cooldown_seconds)) - now
        return remaining if remaining > 0.0 else 0.0

    def preflight(self, *, model_id: str, operation: str) -> str:
        """Validate scheduler readiness, model/capability registration, and queue capacity before heavy decoding."""
        if self._stopping or not self._started:
            raise SchedulerUnavailableError("GPU worker scheduler is not accepting requests.")
        canonical = self._registry.resolve_id(model_id)
        if canonical is None:
            raise UnknownModelError(f"Unknown model {model_id!r}.")
        adapter = self._registry.get(canonical)
        if operation not in adapter.capabilities:
            raise UnknownModelError(f"Model {canonical!r} does not support operation {operation!r}.")
        self._purge_cancelled_locked()
        settings = self._settings_store.snapshot()
        if len(self._queue) >= settings.max_queue_size:
            raise QueueFullError(
                f"GPU worker queue is full ({len(self._queue)}/{settings.max_queue_size})."
            )
        return canonical

    def status_snapshot(self) -> dict[str, Any]:
        """Return live scheduler telemetry for /v1/status and /admin/v1/stats."""
        self._purge_cancelled_locked()
        now = self._clock()
        settings = self._settings_store.snapshot()
        by_prio = {"high": 0, "normal": 0, "low": 0}
        for job in self._queue:
            by_prio[job.priority] += 1
        by_prio["total"] = len(self._queue)

        active_view: dict[str, Any] | None = None
        if self._active_job_meta is not None:
            started_mono = float(self._active_job_meta["started_mono"])
            active_view = {
                "id": self._active_job_meta["id"],
                "model": self._active_job_meta["model"],
                "operation": self._active_job_meta["operation"],
                "priority": self._active_job_meta["priority"],
                "started_at": self._active_job_meta["started_at"],
                "elapsed_ms": round(max(0.0, (now - started_mono) * 1000.0), 2),
            }

        avg_latency_ms = {
            mid: st.avg_latency_ms for mid, st in self._model_stats.items() if st.requests > 0
        }
        return {
            "device": settings.device,
            "loaded_model": self._loaded_model,
            "loaded_device": self._loaded_device,
            "active_job": active_view,
            "queue_depth": by_prio,
            "max_queue_size": settings.max_queue_size,
            "high_cooldown_seconds": settings.high_cooldown_seconds,
            "cooldown_remaining_seconds": round(self._cooldown_remaining(now, settings), 3),
            "idle_timeout_seconds": settings.idle_timeout_seconds,
            "total_requests": self._total_requests,
            "total_swaps": self._total_swaps,
            "avg_latency_ms": avg_latency_ms,
            "models": {mid: st.to_dict() for mid, st in self._model_stats.items()},
            "last_error": self._last_error,
        }

    async def submit(
        self,
        *,
        model_id: str,
        operation: str,
        payload: dict[str, Any],
        priority: PriorityLevel = "normal",
        timeout_seconds: float | None = None,
    ) -> Any:
        """Enqueue an inference job and await its result with timeout and cancellation cleanup."""
        if self._stopping or not self._started:
            raise SchedulerUnavailableError("GPU worker scheduler is not accepting requests.")
        canonical = self._registry.resolve_id(model_id)
        if canonical is None:
            raise UnknownModelError(f"Unknown model {model_id!r}.")
        adapter = self._registry.get(canonical)
        if operation not in adapter.capabilities:
            raise UnknownModelError(f"Model {canonical!r} does not support operation {operation!r}.")
        if priority not in PRIORITY_VALUES:
            raise ValueError(f"Unsupported priority {priority!r}.")

        self._purge_cancelled_locked()
        settings = self._settings_store.snapshot()
        if len(self._queue) >= settings.max_queue_size:
            raise QueueFullError(
                f"GPU worker queue is full ({len(self._queue)}/{settings.max_queue_size})."
            )

        loop = asyncio.get_running_loop()
        self._seq += 1
        job = _QueuedJob(
            job_id=uuid.uuid4().hex[:12],
            seq=self._seq,
            model_id=canonical,
            operation=operation,
            payload=payload,
            priority=priority,
            priority_value=PRIORITY_VALUES[priority],
            enqueued_at=self._clock(),
            future=loop.create_future(),
        )
        self._queue.append(job)
        self._wakeup.set()

        effective_timeout = self._default_timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        try:
            return await asyncio.wait_for(asyncio.shield(job.future), timeout=effective_timeout)
        except asyncio.TimeoutError as exc:
            self._cancel_job(job)
            raise JobTimeoutError(
                f"Inference job {job.job_id} ({canonical}/{operation}) timed out after {effective_timeout:.1f}s."
            ) from exc
        except asyncio.CancelledError:
            self._cancel_job(job)
            raise

    def _cancel_job(self, job: _QueuedJob) -> None:
        job.cancelled = True
        job.cancel_event.set()
        if not job.started:
            try:
                self._queue.remove(job)
            except ValueError:
                pass
            if not job.future.done():
                job.future.set_exception(JobCancelledError(f"Job {job.job_id} cancelled."))
        # Consume any exception if the worker finishes after the caller already abandoned the future.
        job.future.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)

    async def _unload_current(self) -> None:
        """Unload whichever resident model is currently loaded and flush CUDA caches."""
        model_id = self._loaded_model
        if model_id is None:
            return
        adapter = self._registry.get(model_id)
        try:
            if not adapter.is_subprocess:
                await asyncio.shield(asyncio.to_thread(adapter.unload))
            else:
                adapter.unload()
        except Exception:
            _logger.exception("Error unloading model %s", model_id)
        finally:
            self._loaded_model = None
            self._loaded_device = None
            self._loaded_requested_device = None
            if self._cooldown_model == model_id:
                self._cooldown_model = None
                self._last_high_completed_at = None

    def _select_next_job(self, now: float, settings: RuntimeSettings) -> tuple[_QueuedJob | None, float | None, bool]:
        """Select the next eligible job, or return (None, wait_timeout, should_idle_unload)."""
        self._purge_cancelled_locked()
        cooldown_rem = self._cooldown_remaining(now, settings)

        if not self._queue:
            if self._loaded_model is not None:
                # Immediately unload if admin switched compute device while idle.
                if self._loaded_requested_device != settings.device:
                    return None, 0.0, True
                if settings.idle_timeout_seconds > 0:
                    idle_rem = (self._last_activity_at + float(settings.idle_timeout_seconds)) - now
                    if idle_rem <= 0.0:
                        return None, 0.0, True
                    return None, idle_rem, False
            return None, None, False

        eligible: list[_QueuedJob] = []
        for job in self._queue:
            if job.priority_value >= PRIORITY_VALUES["normal"]:
                eligible.append(job)
            elif cooldown_rem <= 0.0 or job.model_id == self._loaded_model:
                eligible.append(job)

        if not eligible:
            # Only low-priority jobs for other models are queued; wait until cooldown expires.
            return None, max(0.001, cooldown_rem), False

        top_prio = max(j.priority_value for j in eligible)
        tier = [j for j in eligible if j.priority_value == top_prio]
        oldest = tier[0]
        chosen = oldest

        # Only apply model affinity when the currently resident model matches the active target device.
        device_matches = self._loaded_requested_device == settings.device
        if self._loaded_model is not None and device_matches:
            if oldest.model_id == self._loaded_model:
                self._affinity_streak[top_prio] = 0
            else:
                affinity_candidate = next((j for j in tier if j.model_id == self._loaded_model), None)
                if affinity_candidate is not None and self._affinity_streak[top_prio] < self._max_affinity_streak:
                    chosen = affinity_candidate
                    self._affinity_streak[top_prio] += 1
                else:
                    self._affinity_streak[top_prio] = 0
        else:
            self._affinity_streak[top_prio] = 0

        self._queue.remove(chosen)
        return chosen, 0.0, False

    async def _execute_job(self, job: _QueuedJob) -> None:
        if job.cancelled or job.future.done():
            return

        job.started = True
        settings = self._settings_store.snapshot()
        target_device = settings.device
        adapter = self._registry.get(job.model_id)
        stats = self._model_stats.setdefault(job.model_id, _ModelStats())

        started_mono = self._clock()
        self._active_job_obj = job
        self._active_job_meta = {
            "id": job.job_id,
            "model": job.model_id,
            "operation": job.operation,
            "priority": job.priority,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "started_mono": started_mono,
        }

        try:
            # Strict single-resident 3GB VRAM guarantee: always unload any different resident
            # model (or same model on a different device) before loading/launching the next one.
            if self._loaded_model is not None:
                different_model = self._loaded_model != adapter.model_id
                different_device = self._loaded_requested_device != target_device
                if different_model or different_device or adapter.is_subprocess:
                    prev_model = self._loaded_model
                    await self._unload_current()
                    if prev_model != adapter.model_id:
                        self._total_swaps += 1

            if job.cancel_event.is_set():
                raise JobCancelledError(f"Job {job.job_id} cancelled before execution.")

            if adapter.is_subprocess:
                eff_fn = getattr(adapter, "effective_device", None)
                reported_device = eff_fn(target_device) if callable(eff_fn) else target_device
                self._loaded_model = adapter.model_id
                self._loaded_device = reported_device
                self._loaded_requested_device = target_device
                try:
                    run_async = getattr(adapter, "run_async")
                    result = await run_async(
                        job.operation,
                        job.payload,
                        device=target_device,
                        cancel_event=job.cancel_event,
                    )
                finally:
                    # Subprocess exited -> 100% of its VRAM/RAM is released.
                    self._loaded_model = None
                    self._loaded_device = None
                    self._loaded_requested_device = None
            else:
                if not adapter.is_loaded or adapter.requested_device != target_device:
                    try:
                        await asyncio.shield(asyncio.to_thread(adapter.load, target_device))
                    except BaseException:
                        await asyncio.shield(asyncio.to_thread(adapter.unload))
                        self._loaded_model = None
                        self._loaded_device = None
                        self._loaded_requested_device = None
                        raise
                    self._loaded_model = adapter.model_id
                    self._loaded_device = adapter.loaded_device
                    self._loaded_requested_device = target_device

                if job.cancel_event.is_set():
                    raise JobCancelledError(f"Job {job.job_id} cancelled after model load.")

                # Shield the worker thread so CUDA execution always finishes cleanly before
                # the scheduler can ever unload or load another model.
                try:
                    result = await asyncio.shield(
                        asyncio.to_thread(
                            adapter.run,
                            job.operation,
                            job.payload,
                            device=target_device,
                            cancel_event=job.cancel_event,
                        )
                    )
                except BaseException:
                    # Reclaim fragmented CUDA allocations immediately on OOM or runtime failure.
                    await asyncio.shield(asyncio.to_thread(release_torch_cuda_cache))
                    raise

            elapsed_ms = max(0.0, (self._clock() - started_mono) * 1000.0)
            self._total_requests += 1
            stats.requests += 1
            stats.total_latency_ms += elapsed_ms
            stats.last_latency_ms = elapsed_ms

            if job.priority == "high" and not adapter.is_subprocess and self._loaded_model == job.model_id:
                self._last_high_completed_at = self._clock()
                self._cooldown_model = job.model_id

            if not job.future.done():
                job.future.set_result(result)
        except Exception as exc:
            if not isinstance(exc, JobCancelledError):
                self._total_requests += 1
                stats.errors += 1
                self._last_error = _sanitize_error_summary(f"{job.model_id}/{job.operation}: {type(exc).__name__}")
            if not job.future.done():
                job.future.set_exception(exc)
        finally:
            self._active_job_obj = None
            self._active_job_meta = None
            self._last_activity_at = self._clock()

    async def _worker_loop(self) -> None:
        try:
            while not self._stopping:
                self._wakeup.clear()
                now = self._clock()
                settings = self._settings_store.snapshot()
                job, wait_timeout, should_unload = self._select_next_job(now, settings)

                if job is not None:
                    await self._execute_job(job)
                    continue

                if should_unload:
                    await self._unload_current()
                    continue

                if self._stopping:
                    break

                if wait_timeout is None:
                    await self._wakeup.wait()
                else:
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=wait_timeout)
                    except asyncio.TimeoutError:
                        pass
        finally:
            await self._unload_current()
