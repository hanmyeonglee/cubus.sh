"""Shared fake ModelAdapter implementations and strict VRAM residency tracker for fast local tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import threading
from typing import Any

from app.models import ModelRegistry
from app.models.base import InputTooLongError, JobCancelledError, ModelError
from app.models.classifiers import build_classification_item_result


@dataclass
class VramTracker:
    """Tracks every model load/unload/run event and asserts strict single-residency on CUDA."""

    loaded_models: dict[str, str] = field(default_factory=dict)
    max_concurrent_loaded: int = 0
    events: list[tuple[str, str, str | None]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record_load(self, model_id: str, device: str) -> None:
        with self._lock:
            self.loaded_models[model_id] = device
            self.max_concurrent_loaded = max(self.max_concurrent_loaded, len(self.loaded_models))
            self.events.append(("load", model_id, device))
            if len(self.loaded_models) > 1:
                raise AssertionError(
                    f"Single-resident VRAM invariant violated: {self.loaded_models!r}"
                )

    def record_unload(self, model_id: str) -> None:
        with self._lock:
            prev = self.loaded_models.pop(model_id, None)
            self.events.append(("unload", model_id, prev))

    def record_run(self, model_id: str, operation: str) -> None:
        with self._lock:
            self.events.append(("run", model_id, operation))


class FakeResidentModel:
    """Fake PyTorch resident model supporting configurable delays, gates, and errors."""

    def __init__(
        self,
        model_id: str,
        *,
        aliases: tuple[str, ...] = (),
        capabilities: tuple[str, ...] = ("embed_text",),
        dim: int | None = 4,
        tracker: VramTracker | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.model_id = model_id
        self.aliases = aliases
        self.capabilities = capabilities
        self.dim = dim
        self.is_subprocess = False
        self._tracker = tracker or VramTracker()
        self._delay_seconds = delay_seconds
        self._loaded = False
        self._loaded_device: str | None = None
        self._requested_device: str | None = None
        self.run_gate: threading.Event | None = None
        self.entered_run: threading.Event | None = None
        self.fail_next_error: Exception | None = None

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def loaded_device(self) -> str | None:
        return self._loaded_device

    @property
    def requested_device(self) -> str | None:
        return self._requested_device

    def load(self, device: str) -> None:
        if self._loaded and self._requested_device == device:
            return
        if self._loaded:
            self.unload()
        self._loaded = True
        self._loaded_device = device
        self._requested_device = device
        self._tracker.record_load(self.model_id, device)

    def unload(self) -> None:
        if not self._loaded:
            return
        self._loaded = False
        self._loaded_device = None
        self._requested_device = None
        self._tracker.record_unload(self.model_id)

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> Any:
        del device
        assert self._loaded, f"{self.model_id} run called while unloaded!"
        self._tracker.record_run(self.model_id, operation)
        if self.entered_run is not None:
            self.entered_run.set()
        if self.run_gate is not None:
            while not self.run_gate.wait(timeout=0.01):
                if cancel_event.is_set():
                    raise JobCancelledError(f"{self.model_id} cancelled while gated.")
        if self._delay_seconds > 0:
            deadline = threading.Event()
            deadline.wait(self._delay_seconds)
        if cancel_event.is_set():
            raise JobCancelledError(f"{self.model_id} cancelled.")
        if self.fail_next_error is not None:
            err = self.fail_next_error
            self.fail_next_error = None
            raise err

        if operation == "embed_text":
            texts = payload["texts"]
            assert self.dim is not None
            return {
                "model": self.model_id,
                "dim": self.dim,
                "vectors": [[1.0] + [0.0] * (self.dim - 1) for _ in texts],
            }
        if operation in ("embed_image", "embed_image_text"):
            items = payload.get("images") or payload.get("texts") or []
            assert self.dim is not None
            return {
                "model": self.model_id,
                "dim": self.dim,
                "vectors": [[0.0, 1.0] + [0.0] * (self.dim - 2) for _ in items],
            }
        if operation in ("embed_audio", "embed_audio_text"):
            items = payload.get("waveforms") or payload.get("texts") or []
            assert self.dim is not None
            return {
                "model": self.model_id,
                "dim": self.dim,
                "vectors": [[0.0, 0.0, 1.0] + [0.0] * (self.dim - 3) for _ in items],
            }
        if operation == "classify":
            results = []
            for idx, item in enumerate(payload["items"]):
                if "TOO_LONG" in item["text"]:
                    raise InputTooLongError("Prepared input exceeds token limit.")
                labels = list(item["labels"].keys()) if isinstance(item["labels"], dict) else list(item["labels"])
                multi = bool(item.get("multi_label", False))
                if multi:
                    probs = {lbl: round(0.8 - 0.1 * i, 4) for i, lbl in enumerate(labels)}
                else:
                    n = len(labels)
                    first = 0.75
                    rest = (1.0 - first) / max(1, n - 1)
                    probs = {lbl: (first if i == 0 else rest) for i, lbl in enumerate(labels)}
                results.append(build_classification_item_result(idx, probs, prompt_tokens=12 + len(labels)))
            total_tokens = sum(r["prompt_tokens"] for r in results)
            return {
                "model": self.model_id,
                "results": results,
                "usage": {"prompt_tokens": total_tokens, "total_tokens": total_tokens},
            }
        raise ModelError(f"Unsupported fake op {operation}")


class FakeSubprocessChatModel:
    """Fake llama-cli subprocess model that verifies no PyTorch model is loaded while running."""

    model_id: str = "qwen2.5-1.5b"
    aliases: tuple[str, ...] = ("qwen2.5-1.5b-instruct-q4_k_m",)
    capabilities: tuple[str, ...] = ("chat",)
    dim: int | None = None
    is_subprocess: bool = True

    def __init__(self, *, tracker: VramTracker | None = None, delay_seconds: float = 0.0) -> None:
        self._tracker = tracker or VramTracker()
        self._delay_seconds = delay_seconds
        self._running_device: str | None = None
        self.last_device: str | None = None

    @property
    def is_loaded(self) -> bool:
        return self._running_device is not None

    @property
    def loaded_device(self) -> str | None:
        return self._running_device

    @property
    def requested_device(self) -> str | None:
        return self._running_device

    def load(self, device: str) -> None:
        del device

    def unload(self) -> None:
        self._running_device = None

    def run(self, operation: str, payload: dict[str, Any], *, device: str, cancel_event: threading.Event) -> Any:
        raise NotImplementedError

    async def run_async(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        del operation
        # Verify strictly 0 PyTorch models are resident when subprocess launches!
        self._tracker.record_load(self.model_id, device)
        self._running_device = device
        self.last_device = device
        try:
            self._tracker.record_run(self.model_id, "chat")
            if self._delay_seconds > 0:
                await asyncio.sleep(self._delay_seconds)
            if cancel_event.is_set():
                raise JobCancelledError("chat cancelled")
            return {"model": self.model_id, "content": f"reply:{payload['user']}"}
        finally:
            self._running_device = None
            self._tracker.record_unload(self.model_id)


def build_fake_registry(tracker: VramTracker | None = None) -> tuple[ModelRegistry, VramTracker]:
    shared = tracker or VramTracker()
    registry = ModelRegistry(
        [
            FakeResidentModel("bge-m3", aliases=("BAAI/bge-m3",), capabilities=("embed_text",), dim=1024, tracker=shared),
            FakeResidentModel(
                "siglip2",
                aliases=("google/siglip2-base-patch16-224",),
                capabilities=("embed_image", "embed_image_text"),
                dim=768,
                tracker=shared,
            ),
            FakeResidentModel(
                "clap",
                aliases=("laion/clap-htsat-unfused",),
                capabilities=("embed_audio", "embed_audio_text"),
                dim=512,
                tracker=shared,
            ),
            FakeResidentModel(
                "amber-150m",
                aliases=("MLukauskas/amber-150m",),
                capabilities=("classify",),
                dim=None,
                tracker=shared,
            ),
            FakeResidentModel(
                "bge-m3-zeroshot-v2.0",
                aliases=("MoritzLaurer/bge-m3-zeroshot-v2.0",),
                capabilities=("classify",),
                dim=None,
                tracker=shared,
            ),
            FakeSubprocessChatModel(tracker=shared),
        ]
    )
    return registry, shared
