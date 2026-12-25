"""Tests for GpuScheduler: priority, cooldown, affinity, starvation bound, idle unload, cancellation."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from app.config import RuntimeSettings, RuntimeSettingsStore
from app.models.base import JobCancelledError
from app.queue import GpuScheduler, JobTimeoutError, QueueFullError
from tests.fakes import FakeResidentModel, VramTracker, build_fake_registry


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_priority_ordering_high_before_normal_before_low() -> None:
    registry, tracker = build_fake_registry()
    bge = registry.get("bge-m3")
    assert isinstance(bge, FakeResidentModel)
    bge.entered_run = threading.Event()
    bge.run_gate = threading.Event()

    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        # Hold the GPU busy with an initial job so we can enqueue multiple priorities deterministically.
        first = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["seed"]}, priority="normal")
        )
        await asyncio.to_thread(bge.entered_run.wait, 2.0)

        order: list[str] = []

        async def _track(name: str, model: str, op: str, payload: dict, prio: str) -> None:
            await sched.submit(model_id=model, operation=op, payload=payload, priority=prio)  # type: ignore[arg-type]
            order.append(name)

        t_low = asyncio.create_task(_track("low", "clap", "embed_audio_text", {"texts": ["a"]}, "low"))
        t_normal = asyncio.create_task(_track("normal", "siglip2", "embed_image_text", {"texts": ["b"]}, "normal"))
        t_high = asyncio.create_task(_track("high", "amber-150m", "classify", {"items": [{"text": "hi", "labels": ["a", "b"]}]}, "high"))
        t_critical = asyncio.create_task(_track("critical", "siglip2", "embed_image_text", {"texts": ["c"]}, "critical"))
        await asyncio.sleep(0.02)

        bge.run_gate.set()
        await asyncio.gather(first, t_low, t_normal, t_high, t_critical)

        assert order == ["critical", "high", "normal", "low"]
        assert tracker.max_concurrent_loaded == 1
        snap = sched.status_snapshot()
        assert snap["total_requests"] == 5
        assert snap["total_swaps"] == 4
    finally:
        await sched.stop()


async def test_anti_thrashing_cooldown_blocks_low_swap_but_allows_same_model_and_high_normal() -> None:
    registry, tracker = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=10, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        # Run a high-priority job on amber-150m to start cooldown.
        await sched.submit(
            model_id="amber-150m",
            operation="classify",
            payload={"items": [{"text": "hello", "labels": ["a", "b"]}]},
            priority="high",
        )
        assert sched.status_snapshot()["loaded_model"] == "amber-150m"
        assert sched.status_snapshot()["cooldown_remaining_seconds"] > 0

        # Enqueue a low-priority job for a DIFFERENT model (siglip2): must stay queued during cooldown.
        low_diff = asyncio.create_task(
            sched.submit(model_id="siglip2", operation="embed_image_text", payload={"texts": ["cat"]}, priority="low")
        )
        await asyncio.sleep(0.05)
        assert not low_diff.done()
        assert sched.status_snapshot()["loaded_model"] == "amber-150m"

        # A low-priority job for the SAME currently loaded model (amber-150m) runs immediately!
        same_res = await sched.submit(
            model_id="amber-150m",
            operation="classify",
            payload={"items": [{"text": "same model", "labels": ["x", "y"]}]},
            priority="low",
        )
        assert same_res["model"] == "amber-150m"
        assert not low_diff.done()

        # A normal-priority job for a different model (bge-m3) swaps immediately despite cooldown!
        normal_res = await sched.submit(
            model_id="bge-m3",
            operation="embed_text",
            payload={"texts": ["swap now"]},
            priority="normal",
        )
        assert normal_res["model"] == "bge-m3"

        # Now that amber-150m was evicted by normal_res, cooldown is cleared and low_diff completes!
        low_res = await asyncio.wait_for(low_diff, timeout=1.0)
        assert low_res["model"] == "siglip2"
        assert tracker.max_concurrent_loaded == 1
    finally:
        await sched.stop()


async def test_cooldown_expires_naturally_and_via_admin_patch() -> None:
    registry, _ = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=30, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hi"]}, priority="high")
        low_task = asyncio.create_task(
            sched.submit(model_id="siglip2", operation="embed_image_text", payload={"texts": ["x"]}, priority="low")
        )
        await asyncio.sleep(0.05)
        assert not low_task.done()

        # Admin patches high_cooldown_seconds -> 0; scheduler must wake up immediately!
        store.apply_patch({"high_cooldown_seconds": 0})
        res = await asyncio.wait_for(low_task, timeout=1.0)
        assert res["model"] == "siglip2"
    finally:
        await sched.stop()


async def test_same_priority_model_affinity_with_starvation_bound() -> None:
    registry, tracker = build_fake_registry()
    bge = registry.get("bge-m3")
    assert isinstance(bge, FakeResidentModel)
    bge.entered_run = threading.Event()
    bge.run_gate = threading.Event()

    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store, max_affinity_streak=4)
    await sched.start()
    try:
        # Hold GPU with bge-m3 loaded.
        seed = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["seed"]}, priority="low")
        )
        await asyncio.to_thread(bge.entered_run.wait, 2.0)

        completed: list[str] = []

        async def _job(tag: str, model: str, op: str) -> None:
            await sched.submit(model_id=model, operation=op, payload={"texts": [tag]}, priority="low")
            completed.append(tag)

        # Enqueue 1 siglip2 waiter FIRST, then 5 bge-m3 affinity jobs behind it.
        tasks = [
            asyncio.create_task(_job("siglip-0", "siglip2", "embed_image_text")),
            asyncio.create_task(_job("bge-1", "bge-m3", "embed_text")),
            asyncio.create_task(_job("bge-2", "bge-m3", "embed_text")),
            asyncio.create_task(_job("bge-3", "bge-m3", "embed_text")),
            asyncio.create_task(_job("bge-4", "bge-m3", "embed_text")),
            asyncio.create_task(_job("bge-5", "bge-m3", "embed_text")),
        ]
        await asyncio.sleep(0.02)
        bge.run_gate.set()
        await asyncio.gather(seed, *tasks)

        # Max 4 affinity picks ahead of siglip-0, then siglip-0 MUST run before bge-5!
        assert completed == ["bge-1", "bge-2", "bge-3", "bge-4", "siglip-0", "bge-5"]
        assert tracker.max_concurrent_loaded == 1
    finally:
        await sched.stop()


async def test_single_resident_unloads_pytorch_before_subprocess_chat() -> None:
    registry, tracker = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hi"]}, priority="high")
        assert sched.status_snapshot()["loaded_model"] == "bge-m3"

        chat_res = await sched.submit(
            model_id="qwen2.5-1.5b",
            operation="chat",
            payload={"system": "sys", "user": "hello"},
            priority="normal",
        )
        assert chat_res == {"model": "qwen2.5-1.5b", "content": "reply:hello"}
        # Subprocess model must NOT stay loaded after exit, and bge-m3 was unloaded before chat launched.
        assert sched.status_snapshot()["loaded_model"] is None
        assert tracker.max_concurrent_loaded == 1

        # Verify unload of bge-m3 happened strictly before load of qwen2.5-1.5b.
        unload_idx = tracker.events.index(("unload", "bge-m3", "cuda"))
        chat_load_idx = tracker.events.index(("load", "qwen2.5-1.5b", "cuda"))
        assert unload_idx < chat_load_idx
    finally:
        await sched.stop()


async def test_idle_vram_unload_and_device_switch_unload() -> None:
    clock = FakeClock(1000.0)
    registry, tracker = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=1, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store, clock=clock)
    await sched.start()
    try:
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hi"]}, priority="normal")
        assert sched.status_snapshot()["loaded_model"] == "bge-m3"

        # Advance virtual clock past idle_timeout_seconds=1 and wake scheduler via settings listener or short sleep.
        clock.advance(2.0)
        # Trigger wakeup via same-value patch so test finishes in milliseconds without waiting real 1s.
        store.apply_patch({"idle_timeout_seconds": 1})
        await asyncio.sleep(0.05)
        assert sched.status_snapshot()["loaded_model"] is None

        # Load on cuda again, then switch device to cpu -> must immediately unload stranded CUDA model.
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["again"]}, priority="normal")
        assert sched.status_snapshot()["loaded_device"] == "cuda"
        store.apply_patch({"device": "cpu"})
        await asyncio.sleep(0.05)
        assert sched.status_snapshot()["loaded_model"] is None

        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["on cpu"]}, priority="normal")
        assert sched.status_snapshot()["loaded_device"] == "cpu"
        assert tracker.max_concurrent_loaded == 1
    finally:
        await sched.stop()


async def test_queue_full_and_timeout_and_cancellation() -> None:
    registry, _ = build_fake_registry()
    bge = registry.get("bge-m3")
    assert isinstance(bge, FakeResidentModel)
    bge.entered_run = threading.Event()
    bge.run_gate = threading.Event()

    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, max_queue_size=8))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        # Hold the active worker slot.
        active = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hold"]}, priority="high")
        )
        await asyncio.to_thread(bge.entered_run.wait, 2.0)

        # Fill queue to capacity (8).
        queued = [
            asyncio.create_task(
                sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": [f"q{i}"]}, priority="low")
            )
            for i in range(8)
        ]
        await asyncio.sleep(0.02)
        assert sched.status_snapshot()["queue_depth"]["total"] == 8

        # 9th queued item must be rejected with QueueFullError.
        with pytest.raises(QueueFullError):
            await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["overflow"]}, priority="low")

        # Cancel one queued job -> immediately frees a slot and never runs.
        queued[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued[0]
        assert sched.status_snapshot()["queue_depth"]["total"] == 7

        # Submit one with a very short timeout -> raises JobTimeoutError and removes from queue.
        with pytest.raises(JobTimeoutError):
            await sched.submit(
                model_id="bge-m3",
                operation="embed_text",
                payload={"texts": ["short"]},
                priority="low",
                timeout_seconds=0.03,
            )
        assert sched.status_snapshot()["queue_depth"]["total"] == 7

        bge.run_gate.set()
        await asyncio.gather(active, *queued[1:])
        assert sched.status_snapshot()["queue_depth"]["total"] == 0
    finally:
        await sched.stop()


async def test_device_switch_during_cooldown_unblocks_queued_low_job() -> None:
    registry, tracker = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=30, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        # High job completes on cuda -> starts 30s cooldown on bge-m3.
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hi"]}, priority="high")
        low_other = asyncio.create_task(
            sched.submit(model_id="siglip2", operation="embed_image_text", payload={"texts": ["x"]}, priority="low")
        )
        await asyncio.sleep(0.05)
        assert not low_other.done()

        # Switch device cuda -> cpu via Admin API while cooldown is active and low_other is waiting.
        store.apply_patch({"device": "cpu"})
        res = await asyncio.wait_for(low_other, timeout=1.0)
        assert res["model"] == "siglip2"
        assert sched.status_snapshot()["loaded_device"] == "cpu"
        assert tracker.max_concurrent_loaded == 1
    finally:
        await sched.stop()


async def test_begin_drain_rejects_queued_jobs_and_sanitizes_last_error() -> None:
    from app.queue import SchedulerUnavailableError

    registry, _ = build_fake_registry()
    bge = registry.get("bge-m3")
    assert isinstance(bge, FakeResidentModel)
    bge.fail_next_error = RuntimeError("sensitive stderr\nline2")

    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0))
    sched = GpuScheduler(registry=registry, settings_store=store)
    await sched.start()
    try:
        with pytest.raises(RuntimeError):
            await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["err"]})
        last_err = sched.status_snapshot()["last_error"]
        assert last_err == "bge-m3/embed_text: RuntimeError"

        bge.entered_run = threading.Event()
        bge.run_gate = threading.Event()
        active = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hold"]}, priority="high")
        )
        await asyncio.to_thread(bge.entered_run.wait, 2.0)
        queued = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["q"]}, priority="low")
        )
        await asyncio.sleep(0.02)

        sched.begin_drain()
        with pytest.raises(SchedulerUnavailableError):
            await queued
        with pytest.raises(JobCancelledError):
            await active
    finally:
        await sched.stop()


class _FakeCoResidentEncoder(FakeResidentModel):
    """Fake dual-mode encoder supporting lightweight text-only co-residency and full exclusive mode."""

    def __init__(
        self,
        model_id: str,
        *,
        capabilities: tuple[str, ...],
        co_resident_ops: tuple[str, ...],
        dim: int,
    ) -> None:
        super().__init__(model_id, capabilities=capabilities, dim=dim, tracker=VramTracker())
        self.co_resident_ops = co_resident_ops
        self._load_mode: str | None = None
        self.load_events: list[tuple[str, str]] = []
        self.run_batch_sizes: list[int] = []
        self.oom_once_on_text_load = False

    @property
    def load_mode(self) -> str | None:
        return self._load_mode

    def load_text_only(self, device: str) -> None:
        if self._loaded and self._requested_device == device:
            return
        if self.oom_once_on_text_load:
            self.oom_once_on_text_load = False
            raise RuntimeError("CUDA out of memory")
        self._loaded = True
        self._loaded_device = device
        self._requested_device = device
        self._load_mode = "text"
        self.load_events.append(("load_text", device))

    def load(self, device: str) -> None:
        if self._loaded and self._load_mode == "full" and self._requested_device == device:
            return
        self._loaded = True
        self._loaded_device = device
        self._requested_device = device
        self._load_mode = "full"
        self.load_events.append(("load_full", device))

    def unload(self) -> None:
        if not self._loaded:
            return
        self._loaded = False
        self._loaded_device = None
        self._requested_device = None
        self._load_mode = None
        self.load_events.append(("unload", "none"))

    def run(self, operation: str, payload: dict, *, device: str, cancel_event: threading.Event):  # type: ignore[override]
        if operation in ("embed_text", "embed_image_text", "embed_audio_text"):
            texts = payload["texts"]
            self.run_batch_sizes.append(len(texts))
            # Return distinct deterministic vector per text so batch slicing is verified strictly.
            return {
                "model": self.model_id,
                "dim": self.dim,
                "vectors": [[float(len(t))] + [0.0] * ((self.dim or 4) - 1) for t in texts],
            }
        return super().run(operation, payload, device=device, cancel_event=cancel_event)


async def test_coresident_text_encoders_zero_swaps_and_exclusive_eviction() -> None:
    from app.models import ModelRegistry

    bge = _FakeCoResidentEncoder("bge-m3", capabilities=("embed_text",), co_resident_ops=("embed_text",), dim=4)
    sig = _FakeCoResidentEncoder(
        "siglip2", capabilities=("embed_image", "embed_image_text"), co_resident_ops=("embed_image_text",), dim=4
    )
    clap = _FakeCoResidentEncoder(
        "clap", capabilities=("embed_audio", "embed_audio_text"), co_resident_ops=("embed_audio_text",), dim=4
    )
    clf = FakeResidentModel("amber-150m", capabilities=("classify",), dim=None)
    reg = ModelRegistry([bge, sig, clap, clf])
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=reg, settings_store=store)
    await sched.start()
    try:
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["a"]}, priority="high")
        await sched.submit(model_id="siglip2", operation="embed_image_text", payload={"texts": ["bb"]}, priority="high")
        await sched.submit(model_id="clap", operation="embed_audio_text", payload={"texts": ["ccc"]}, priority="high")
        snap = sched.status_snapshot()
        assert snap["total_swaps"] == 0
        assert set(snap["loaded_models"]) == {"bge-m3", "siglip2", "clap"}
        assert bge.load_mode == "text" and sig.load_mode == "text" and clap.load_mode == "text"

        # Exclusive embed_image must unload bge-m3 + clap and reload siglip2 in full mode.
        await sched.submit(model_id="siglip2", operation="embed_image", payload={"images": ["img"]}, priority="low")
        snap2 = sched.status_snapshot()
        assert snap2["total_swaps"] == 1
        assert snap2["loaded_models"] == ["siglip2"]
        assert sig.load_mode == "full" and not bge.is_loaded and not clap.is_loaded

        # Exclusive classify evicts siglip2 full.
        await sched.submit(
            model_id="amber-150m",
            operation="classify",
            payload={"items": [{"text": "hi", "labels": ["x", "y"]}]},
            priority="high",
        )
        assert sched.status_snapshot()["loaded_models"] == ["amber-150m"]
        assert not sig.is_loaded
    finally:
        await sched.stop()


async def test_coresident_oom_fallback_evicts_and_recovers() -> None:
    from app.models import ModelRegistry

    bge = _FakeCoResidentEncoder("bge-m3", capabilities=("embed_text",), co_resident_ops=("embed_text",), dim=4)
    clap = _FakeCoResidentEncoder(
        "clap", capabilities=("embed_audio", "embed_audio_text"), co_resident_ops=("embed_audio_text",), dim=4
    )
    clap.oom_once_on_text_load = True
    reg = ModelRegistry([bge, clap])
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=reg, settings_store=store)
    await sched.start()
    try:
        await sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["hello"]}, priority="high")
        res = await sched.submit(model_id="clap", operation="embed_audio_text", payload={"texts": ["piano"]}, priority="high")
        assert res["vectors"][0][0] == 5.0
        assert not bge.is_loaded
        assert sched.status_snapshot()["loaded_models"] == ["clap"]
        assert sched.status_snapshot()["total_swaps"] == 1
    finally:
        await sched.stop()


async def test_micro_batch_coalescing_for_concurrent_high_priority_text_queries() -> None:
    from app.models import ModelRegistry

    bge = _FakeCoResidentEncoder("bge-m3", capabilities=("embed_text",), co_resident_ops=("embed_text",), dim=4)
    bge.entered_run = threading.Event()
    bge.run_gate = threading.Event()
    reg = ModelRegistry([bge])
    store = RuntimeSettingsStore(RuntimeSettings(high_cooldown_seconds=0, idle_timeout_seconds=0, device="cuda"))
    sched = GpuScheduler(registry=reg, settings_store=store)
    await sched.start()
    try:
        # Hold GPU busy with a seed request so the next 4 requests queue up together.
        seed_task = asyncio.create_task(
            sched.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["seed"]}, priority="high")
        )
        # Wait briefly until seed enters run (via FakeResidentModel gate? _FakeCoResidentEncoder overrides run,
        # so use a separate gated model to hold the worker loop cleanly).
        await seed_task

        clf = FakeResidentModel("amber-150m", capabilities=("classify",), dim=None)
        clf.entered_run = threading.Event()
        clf.run_gate = threading.Event()
        reg2 = ModelRegistry([bge, clf])
        sched2 = GpuScheduler(registry=reg2, settings_store=store)
        await sched2.start()
        try:
            bge.run_batch_sizes.clear()
            blocker = asyncio.create_task(
                sched2.submit(
                    model_id="amber-150m",
                    operation="classify",
                    payload={"items": [{"text": "hold", "labels": ["a", "b"]}]},
                    priority="high",
                )
            )
            await asyncio.to_thread(clf.entered_run.wait, 2.0)

            t1 = asyncio.create_task(sched2.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["a"]}, priority="high"))
            t2 = asyncio.create_task(sched2.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["bb"]}, priority="high"))
            t3 = asyncio.create_task(sched2.submit(model_id="bge-m3", operation="embed_text", payload={"texts": ["ccc", "dddd"]}, priority="high"))
            await asyncio.sleep(0.02)

            clf.run_gate.set()
            _, r1, r2, r3 = await asyncio.gather(blocker, t1, t2, t3)
            assert r1["vectors"] == [[1.0, 0.0, 0.0, 0.0]]
            assert r2["vectors"] == [[2.0, 0.0, 0.0, 0.0]]
            assert r3["vectors"] == [[3.0, 0.0, 0.0, 0.0], [4.0, 0.0, 0.0, 0.0]]
            assert bge.run_batch_sizes == [4]
        finally:
            await sched2.stop()
    finally:
        await sched.stop()
