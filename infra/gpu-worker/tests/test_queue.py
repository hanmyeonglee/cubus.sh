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
        await asyncio.sleep(0.02)

        bge.run_gate.set()
        await asyncio.gather(first, t_low, t_normal, t_high)

        assert order == ["high", "normal", "low"]
        assert tracker.max_concurrent_loaded == 1
        snap = sched.status_snapshot()
        assert snap["total_requests"] == 4
        assert snap["total_swaps"] == 3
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
