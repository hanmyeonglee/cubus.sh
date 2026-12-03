"""Base model adapter contract, shared errors, and VRAM release utilities."""

from __future__ import annotations

from collections.abc import Sequence
import gc
import logging
import math
import threading
from typing import Any, Protocol, runtime_checkable

_logger = logging.getLogger(__name__)


class ModelError(RuntimeError):
    """Base error for model loading or inference failures."""


class ModelLoadError(ModelError):
    """Raised when a model checkpoint cannot be loaded or downloaded."""


class InputTooLongError(ValueError):
    """Raised when an input exceeds a model's strict token budget without truncation."""


class JobCancelledError(RuntimeError):
    """Raised when an inference job is cancelled before or during execution."""


def release_torch_cuda_cache() -> None:
    """Explicitly run Python GC and flush PyTorch CUDA allocator caches."""
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
            if hasattr(torch.cuda, "ipc_collect"):
                torch.cuda.ipc_collect()
    except ImportError:
        pass
    except Exception:
        _logger.debug("Ignoring error while clearing CUDA cache", exc_info=True)


def resolve_torch_device_and_dtype(requested: str, precision: str | None = None) -> tuple[Any, Any]:
    """Resolve PyTorch device and dtype, safely falling back to CPU float32 if CUDA is unavailable."""
    import torch

    clean = requested.strip().lower()
    if clean == "cuda" and torch.cuda.is_available():
        device = torch.device("cuda")
    else:
        if clean == "cuda":
            _logger.warning("CUDA requested but unavailable; falling back to CPU float32.")
        device = torch.device("cpu")

    if precision is None or not precision.strip():
        dtype = torch.float32 if device.type == "cpu" else torch.float16
    else:
        key = precision.strip().lower()
        if key in ("fp16", "float16"):
            if device.type == "cpu":
                _logger.warning("FP16 requested on CPU; falling back to float32.")
                dtype = torch.float32
            else:
                dtype = torch.float16
        elif key in ("fp32", "float32"):
            dtype = torch.float32
        else:
            raise ValueError(f"Unsupported precision {precision!r}; expected 'fp16' or 'fp32'.")
    return device, dtype


def l2_normalize_batch(vectors: Sequence[Sequence[float]], expected_dim: int) -> list[list[float]]:
    """Validate finite dimensions and L2-normalize a batch of dense vectors."""
    out: list[list[float]] = []
    for vec in vectors:
        arr = [float(v) for v in vec]
        if len(arr) != expected_dim:
            raise ValueError(f"Encoder returned dim {len(arr)}, expected {expected_dim}.")
        if not all(math.isfinite(v) for v in arr):
            raise ValueError("Encoder returned non-finite embedding values.")
        norm = math.sqrt(sum(v * v for v in arr))
        if norm > 0.0:
            arr = [v / norm for v in arr]
        out.append(arr)
    return out


@runtime_checkable
class ModelAdapter(Protocol):
    """Unified interface for resident PyTorch models and subprocess models managed by the scheduler."""

    model_id: str
    aliases: tuple[str, ...]
    capabilities: tuple[str, ...]
    dim: int | None
    is_subprocess: bool

    @property
    def is_loaded(self) -> bool: ...

    @property
    def loaded_device(self) -> str | None: ...

    @property
    def requested_device(self) -> str | None: ...

    def load(self, device: str) -> None: ...

    def unload(self) -> None: ...

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: threading.Event,
    ) -> Any: ...
