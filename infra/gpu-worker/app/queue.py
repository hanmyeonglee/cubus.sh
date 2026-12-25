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
    "critical": 200,
    "high": 100,
    "normal": 50,
    "low": 10,
}

DEFAULT_MAX_AFFINITY_STREAK = 4
_BATCHABLE_TEXT_OPS: frozenset[str] = frozenset({"embed_text", "embed_image_text", "embed_audio_text"})
_SHORT_QUERY_MAX_CHARS = 512
_MAX_COALESCED_SHORT_TEXTS = 16
_MAX_COALESCED_LONG_TEXTS = 8


def _is_co_resident_op(adapter: Any, operation: str) -> bool:
    if adapter.is_subprocess:
        return False
    return operation in getattr(adapter, "co_resident_ops", ())


def _is_short_text_payload(payload: dict[str, Any]) -> bool:
    texts = payload.get("texts")
    if not isinstance(texts, list) or not texts:
        return False
    return all(isinstance(t, str) and len(t) <= _SHORT_QUERY_MAX_CHARS for t in texts)


def _is_cuda_oom(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "out of memory" in msg or "cudaerrormemoryallocation" in msg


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

        # Resident VRAM tracking: supports single-resident exclusive models and
        # lightweight co-resident query text-encoder towers within the 3GB VRAM cap.
        self._resident_models: dict[str, str] = {}  # model_id -> "text" | "full"
        self._loaded_model: str | None = None
        self._loaded_device: str | None = None
        self._loaded_requested_device: str | None = None
        self._active_job_obj: _QueuedJob | None = None
        self._active_batch: list[_QueuedJob] = []
        self._active_batch_cancel: threading.Event | None = None
        self._active_job_meta: dict[str, Any] | None = None

        # Cooldown, affinity, and idle tracking.
        self._last_high_completed_at: float | None = None
        self._cooldown_model: str | None = None
        self._last_activity_at: float = self._clock()
        self._affinity_streak: dict[int, int] = {200: 0, 100: 0, 50: 0, 10: 0}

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
        for active_job in self._active_batch:
            active_job.cancelled = True
            active_job.cancel_event.set()
        if self._active_batch_cancel is not None:
            self._active_batch_cancel.set()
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
            "loaded_models": list(self._resident_models.keys()),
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
        elif self._active_batch and job in self._active_batch and self._active_batch_cancel is not None:
            if all(j.cancelled for j in self._active_batch):
                self._active_batch_cancel.set()
        # Consume any exception if the worker finishes after the caller already abandoned the future.
        job.future.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)

    async def _unload_models(self, model_ids: list[str]) -> None:
        """Unload specific resident models and refresh residency metadata."""
        for model_id in model_ids:
            adapter = self._registry.get(model_id)
            try:
                if not adapter.is_subprocess:
                    await asyncio.shield(asyncio.to_thread(adapter.unload))
                else:
                    adapter.unload()
            except Exception:
                _logger.exception("Error unloading model %s", model_id)
            finally:
                self._resident_models.pop(model_id, None)
                if self._cooldown_model == model_id:
                    self._cooldown_model = None
                    self._last_high_completed_at = None

        if not self._resident_models:
            self._loaded_model = None
            self._loaded_device = None
            self._loaded_requested_device = None
        elif self._loaded_model not in self._resident_models:
            last_id = next(reversed(self._resident_models))
            last_adapter = self._registry.get(last_id)
            self._loaded_model = last_id
            self._loaded_device = last_adapter.loaded_device
            self._loaded_requested_device = last_adapter.requested_device

    async def _unload_current(self) -> None:
        """Unload all currently resident models and flush CUDA caches."""
        ids = list(self._resident_models.keys())
        if self._loaded_model is not None and self._loaded_model not in ids:
            ids.append(self._loaded_model)
        if not ids:
            return
        await self._unload_models(ids)
        self._loaded_model = None
        self._loaded_device = None
        self._loaded_requested_device = None
        self._cooldown_model = None
        self._last_high_completed_at = None

    def _is_resident_for_job(self, job: _QueuedJob) -> bool:
        mode = self._resident_models.get(job.model_id)
        if mode is None:
            return False
        adapter = self._registry.get(job.model_id)
        if _is_co_resident_op(adapter, job.operation):
            return mode in ("text", "full")
        return mode == "full"

    def _select_next_batch(self, now: float, settings: RuntimeSettings) -> tuple[list[_QueuedJob], float | None, bool]:
        """Select the next eligible job (or coalesced text batch), or wait/idle-unload."""
        self._purge_cancelled_locked()
        cooldown_rem = self._cooldown_remaining(now, settings)

        if not self._queue:
            if self._loaded_model is not None or self._resident_models:
                # Immediately unload if admin switched compute device while idle.
                if self._loaded_requested_device != settings.device:
                    return [], 0.0, True
                if settings.idle_timeout_seconds > 0:
                    idle_rem = (self._last_activity_at + float(settings.idle_timeout_seconds)) - now
                    if idle_rem <= 0.0:
                        return [], 0.0, True
                    return [], idle_rem, False
            return [], None, False

        eligible: list[_QueuedJob] = []
        for job in self._queue:
            if job.priority_value >= PRIORITY_VALUES["normal"]:
                eligible.append(job)
            elif cooldown_rem <= 0.0 or self._is_resident_for_job(job):
                eligible.append(job)

        if not eligible:
            # Only low-priority jobs for non-resident models are queued; wait until cooldown expires.
            return [], max(0.001, cooldown_rem), False

        top_prio = max(j.priority_value for j in eligible)
        tier = [j for j in eligible if j.priority_value == top_prio]
        oldest = tier[0]
        chosen = oldest

        # Only apply model affinity when resident models match the active target device.
        device_matches = self._loaded_requested_device == settings.device
        jumped_ahead = False
        if (self._loaded_model is not None or self._resident_models) and device_matches:
            if self._is_resident_for_job(oldest):
                self._affinity_streak[top_prio] = 0
            else:
                affinity_candidate = next((j for j in tier if self._is_resident_for_job(j)), None)
                if affinity_candidate is not None and self._affinity_streak[top_prio] < self._max_affinity_streak:
                    chosen = affinity_candidate
                    self._affinity_streak[top_prio] += 1
                    jumped_ahead = True
                else:
                    self._affinity_streak[top_prio] = 0
        else:
            self._affinity_streak[top_prio] = 0

        self._queue.remove(chosen)
        batch = [chosen]

        # Greedily coalesce already-queued live (normal/high) text-embedding requests for the
        # same model & operation into one GPU forward pass without adding artificial wait delay.
        if (
            chosen.priority_value >= PRIORITY_VALUES["normal"]
            and chosen.operation in _BATCHABLE_TEXT_OPS
            and isinstance(chosen.payload.get("texts"), list)
        ):
            chosen_short = _is_short_text_payload(chosen.payload)
            max_texts = _MAX_COALESCED_SHORT_TEXTS if chosen_short else _MAX_COALESCED_LONG_TEXTS
            total_texts = len(chosen.payload["texts"])
            max_extra = (self._max_affinity_streak - self._affinity_streak[top_prio]) if jumped_ahead else max_texts
            extra_added = 0
            if total_texts < max_texts and max_extra > 0:
                remaining: list[_QueuedJob] = []
                for cand in self._queue:
                    cand_texts = cand.payload.get("texts")
                    if (
                        not cand.cancelled
                        and not cand.future.done()
                        and cand.model_id == chosen.model_id
                        and cand.operation == chosen.operation
                        and cand.priority_value == chosen.priority_value
                        and isinstance(cand_texts, list)
                        and _is_short_text_payload(cand.payload) == chosen_short
                        and extra_added < max_extra
                        and total_texts + len(cand_texts) <= max_texts
                    ):
                        batch.append(cand)
                        total_texts += len(cand_texts)
                        extra_added += 1
                        if jumped_ahead:
                            self._affinity_streak[top_prio] += 1
                    else:
                        remaining.append(cand)
                self._queue = remaining

        return batch, 0.0, False

    async def _ensure_loaded_for_batch(self, adapter: Any, operation: str, target_device: str) -> None:
        """Ensure adapter is loaded in the required mode while upholding the 3GB VRAM budget."""
        model_id = adapter.model_id
        co_res = _is_co_resident_op(adapter, operation)

        # Device switch always clears all resident models first.
        if self._resident_models and self._loaded_requested_device != target_device:
            await self._unload_current()

        if co_res:
            # Evict any exclusive ("full") resident models, but keep fellow "text" co-resident towers.
            non_coresident = [mid for mid, mode in self._resident_models.items() if mid != model_id and mode != "text"]
            if non_coresident:
                await self._unload_models(non_coresident)
                self._total_swaps += 1

            if model_id not in self._resident_models or not adapter.is_loaded or adapter.requested_device != target_device:
                load_fn = getattr(adapter, "load_text_only", None) or adapter.load
                retry_after_oom = False
                try:
                    await asyncio.shield(asyncio.to_thread(load_fn, target_device))
                except BaseException as exc:
                    await asyncio.shield(asyncio.to_thread(adapter.unload))
                    other_cores = [mid for mid in self._resident_models if mid != model_id]
                    if _is_cuda_oom(exc) and other_cores:
                        retry_after_oom = True
                    else:
                        raise
                # Retry outside the except block so traceback frames release failed CUDA tensors first.
                if retry_after_oom:
                    other_cores = [mid for mid in self._resident_models if mid != model_id]
                    _logger.warning(
                        "CUDA OOM loading co-resident %s; evicting %s and retrying",
                        model_id,
                        other_cores,
                    )
                    await self._unload_models(other_cores)
                    self._total_swaps += 1
                    await asyncio.shield(asyncio.to_thread(release_torch_cuda_cache))
                    await asyncio.shield(asyncio.to_thread(load_fn, target_device))
                self._resident_models[model_id] = getattr(adapter, "load_mode", None) or "text"
            self._loaded_model = model_id
            self._loaded_device = adapter.loaded_device
            self._loaded_requested_device = target_device
            return

        # Exclusive job (embed_image, embed_audio, classify, chat, or non-co-resident adapter).
        to_unload = [mid for mid in self._resident_models if mid != model_id]
        need_self_reload = (
            adapter.is_subprocess
            or self._resident_models.get(model_id) == "text"
            or (model_id in self._resident_models and self._loaded_requested_device != target_device)
        )
        if need_self_reload and model_id in self._resident_models:
            to_unload.append(model_id)
        if to_unload:
            swapped_other = any(mid != model_id for mid in to_unload)
            await self._unload_models(to_unload)
            if swapped_other:
                self._total_swaps += 1

        if not adapter.is_subprocess:
            cur_mode = getattr(adapter, "load_mode", "full")
            if not adapter.is_loaded or adapter.requested_device != target_device or cur_mode != "full":
                try:
                    await asyncio.shield(asyncio.to_thread(adapter.load, target_device))
                except BaseException:
                    await asyncio.shield(asyncio.to_thread(adapter.unload))
                    self._resident_models.pop(model_id, None)
                    self._loaded_model = None
                    self._loaded_device = None
                    self._loaded_requested_device = None
                    raise
                self._resident_models[model_id] = "full"
            self._loaded_model = model_id
            self._loaded_device = adapter.loaded_device
            self._loaded_requested_device = target_device

    async def _execute_batch(self, batch: list[_QueuedJob]) -> None:
        active = [j for j in batch if not j.cancelled and not j.future.done()]
        if not active:
            return

        lead = active[0]
        for j in active:
            j.started = True

        settings = self._settings_store.snapshot()
        target_device = settings.device
        adapter = self._registry.get(lead.model_id)
        stats = self._model_stats.setdefault(lead.model_id, _ModelStats())

        started_mono = self._clock()
        self._active_job_obj = lead
        self._active_batch = active
        batch_cancel = lead.cancel_event if len(active) == 1 else threading.Event()
        self._active_batch_cancel = batch_cancel
        self._active_job_meta = {
            "id": lead.job_id,
            "model": lead.model_id,
            "operation": lead.operation,
            "priority": lead.priority,
            "batch_size": len(active),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "started_mono": started_mono,
        }

        try:
            await self._ensure_loaded_for_batch(adapter, lead.operation, target_device)

            if batch_cancel.is_set() or all(j.cancelled for j in active):
                raise JobCancelledError(f"Job {lead.job_id} cancelled before execution.")

            if adapter.is_subprocess:
                eff_fn = getattr(adapter, "effective_device", None)
                reported_device = eff_fn(target_device) if callable(eff_fn) else target_device
                self._loaded_model = adapter.model_id
                self._loaded_device = reported_device
                self._loaded_requested_device = target_device
                try:
                    run_async = getattr(adapter, "run_async")
                    result = await run_async(
                        lead.operation,
                        lead.payload,
                        device=target_device,
                        cancel_event=batch_cancel,
                    )
                finally:
                    # Subprocess exited -> 100% of its VRAM/RAM is released.
                    self._loaded_model = None
                    self._loaded_device = None
                    self._loaded_requested_device = None
                results_per_job = [result]
            else:
                if len(active) == 1:
                    run_payload = lead.payload
                    slices: list[tuple[int, int]] = []
                else:
                    merged_texts: list[str] = []
                    slices = []
                    for j in active:
                        ts = j.payload["texts"]
                        start = len(merged_texts)
                        merged_texts.extend(ts)
                        slices.append((start, len(merged_texts)))
                    run_payload = {"texts": merged_texts}

                # Shield the worker thread so CUDA execution always finishes cleanly before
                # the scheduler can ever unload or load another model.
                try:
                    combined = await asyncio.shield(
                        asyncio.to_thread(
                            adapter.run,
                            lead.operation,
                            run_payload,
                            device=target_device,
                            cancel_event=batch_cancel,
                        )
                    )
                except BaseException:
                    # Reclaim fragmented CUDA allocations immediately on OOM or runtime failure.
                    await asyncio.shield(asyncio.to_thread(release_torch_cuda_cache))
                    raise

                if len(active) == 1:
                    results_per_job = [combined]
                else:
                    vecs = combined["vectors"]
                    results_per_job = [
                        {
                            "model": combined["model"],
                            "dim": combined["dim"],
                            "vectors": vecs[start:end],
                        }
                        for start, end in slices
                    ]

            elapsed_ms = max(0.0, (self._clock() - started_mono) * 1000.0)
            per_job_ms = elapsed_ms / len(active)
            for j, res in zip(active, results_per_job):
                self._total_requests += 1
                stats.requests += 1
                stats.total_latency_ms += per_job_ms
                stats.last_latency_ms = elapsed_ms
                if not j.future.done():
                    j.future.set_result(res)

            if lead.priority_value >= PRIORITY_VALUES["high"] and not adapter.is_subprocess and self._loaded_model == lead.model_id:
                self._last_high_completed_at = self._clock()
                self._cooldown_model = lead.model_id
        except Exception as exc:
            for j in active:
                if not isinstance(exc, JobCancelledError):
                    self._total_requests += 1
                    stats.errors += 1
                    self._last_error = _sanitize_error_summary(f"{j.model_id}/{j.operation}: {type(exc).__name__}")
                if not j.future.done():
                    j.future.set_exception(exc)
        finally:
            self._active_job_obj = None
            self._active_batch = []
            self._active_batch_cancel = None
            self._active_job_meta = None
            self._last_activity_at = self._clock()

    async def _worker_loop(self) -> None:
        try:
            while not self._stopping:
                self._wakeup.clear()
                now = self._clock()
                settings = self._settings_store.snapshot()
                batch, wait_timeout, should_unload = self._select_next_batch(now, settings)

                if batch:
                    await self._execute_batch(batch)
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
